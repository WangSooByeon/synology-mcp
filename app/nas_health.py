"""NAS 건강 이상 알림: 디스크 SMART·온도·볼륨 용량을 주기 점검해 이상 시에만 알린다.

- dsm.status() → dsm.summarize() 결과를 임계값과 비교한다.
- 이상이 새로 생기면 1회 알리고, 계속 이어지면 다시 알리지 않는다(상태를 DB에 저장).
- 정상으로 돌아오면 복귀 알림을 1회 보낸다.
- DSM 설정이 없으면 루프는 조용히 쉰다. 간격·임계값은 환경변수로 조절:
  NAS_HEALTH_CHECK_MINUTES(기본 30), NAS_HEALTH_VOLUME_PCT(기본 90),
  NAS_HEALTH_DISK_TEMP_C(기본 50), NAS_HEALTH_SYS_TEMP_C(기본 70),
  NAS_HEALTH_ALERTS=0 이면 끔.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time

from . import db, dsm, notify, users

log = logging.getLogger(__name__)

# SMART/디스크/볼륨 상태로 정상으로 보는 값들 (소문자 비교)
_OK_STATUSES = {"", "normal", "healthy", "ok", "good", "정상"}
# 볼륨 상태 중 이상으로 볼 만한 값 (DSM은 normal/crashed/degraded/readonly 등)
_BAD_VOLUME = {"crashed", "degraded", "readonly", "read_only", "damaged", "error", "failed"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def thresholds() -> dict:
    return {
        "volume_pct": _env_float("NAS_HEALTH_VOLUME_PCT", 90),
        "disk_temp_c": _env_float("NAS_HEALTH_DISK_TEMP_C", 50),
        "sys_temp_c": _env_float("NAS_HEALTH_SYS_TEMP_C", 70),
    }


def enabled() -> bool:
    return os.environ.get("NAS_HEALTH_ALERTS", "1").strip().lower() not in ("0", "false", "no", "off")


def interval_minutes() -> float:
    return max(5.0, _env_float("NAS_HEALTH_CHECK_MINUTES", 30))


def evaluate(summary: dict, limits: dict | None = None) -> dict[str, str]:
    """요약 상태 → {이상 키: 설명}. 이상이 없으면 빈 dict."""
    lim = limits or thresholds()
    issues: dict[str, str] = {}
    sys_temp = summary.get("sys_temp")
    if isinstance(sys_temp, (int, float)) and sys_temp >= lim["sys_temp_c"]:
        issues["sys_temp"] = f"시스템 온도 {sys_temp}°C (임계 {lim['sys_temp_c']:.0f}°C)"
    for v in summary.get("volumes") or []:
        name = v.get("name") or "볼륨"
        pct = v.get("used_pct")
        if isinstance(pct, (int, float)) and pct >= lim["volume_pct"]:
            issues[f"volume:{name}"] = (
                f"볼륨 {name} 용량 {pct}% 사용 ({v.get('used_gb', '?')}/{v.get('total_gb', '?')}GB, "
                f"임계 {lim['volume_pct']:.0f}%)"
            )
        status = str(v.get("status") or "").strip().lower()
        if status in _BAD_VOLUME:
            issues[f"volume_status:{name}"] = f"볼륨 {name} 상태 이상: {v.get('status')}"
    for d in summary.get("disks") or []:
        name = d.get("name") or "디스크"
        smart = str(d.get("smart") or "").strip().lower()
        if smart not in _OK_STATUSES:
            issues[f"smart:{name}"] = f"디스크 {name} SMART 이상: {d.get('smart')}"
        status = str(d.get("status") or "").strip().lower()
        if status not in _OK_STATUSES and status not in ("initialized", "not_initialized", "unused"):
            issues[f"disk_status:{name}"] = f"디스크 {name} 상태 이상: {d.get('status')}"
        temp = d.get("temp")
        if isinstance(temp, (int, float)) and temp >= lim["disk_temp_c"]:
            issues[f"disk_temp:{name}"] = f"디스크 {name} 온도 {temp}°C (임계 {lim['disk_temp_c']:.0f}°C)"
    return issues


def _table() -> None:
    db.conn().execute(
        "CREATE TABLE IF NOT EXISTS nas_health_state ("
        " key TEXT PRIMARY KEY, message TEXT NOT NULL, since REAL NOT NULL, last_seen REAL NOT NULL)"
    )


def active_issues() -> dict[str, dict]:
    _table()
    rows = db.conn().execute("SELECT key, message, since, last_seen FROM nas_health_state").fetchall()
    return {r["key"]: dict(r) for r in rows}


async def check_once(status_fn=None, notify_fn=None, limits: dict | None = None) -> dict:
    """한 번 점검 → {issues, new, recovered}. 새 이상/복귀가 있을 때만 알림을 보낸다.

    status_fn: dsm.status() 대체(테스트용, 동기/비동기). notify_fn: notify.send 대체.
    상태 조회 자체가 실패하면 예외를 올리고 저장된 상태는 건드리지 않는다
    (일시적 조회 실패를 '정상 복귀'로 오인해 알림을 보내지 않기 위해).
    """
    if status_fn is not None:
        data = status_fn()
        if inspect.isawaitable(data):
            data = await data
    else:
        data = await dsm.status()
    summary = dsm.summarize(data)
    issues = evaluate(summary, limits)
    prev = active_issues()
    now = time.time()
    new = {k: v for k, v in issues.items() if k not in prev}
    recovered = {k: v["message"] for k, v in prev.items() if k not in issues}
    with db.write_tx() as c:
        c.execute("DELETE FROM nas_health_state")
        c.executemany(
            "INSERT INTO nas_health_state(key, message, since, last_seen) VALUES (?,?,?,?)",
            [(k, msg, prev[k]["since"] if k in prev else now, now) for k, msg in issues.items()],
        )
    send = notify_fn or notify.send
    alerts: list[tuple[str, str]] = []
    if new:
        body = "\n".join(f"- {msg}" for msg in new.values())
        alerts.append(("⚠️ NAS 건강 이상", body + "\nDSM 저장소 관리자에서 확인해 주세요."))
    if recovered:
        body = "\n".join(f"- {msg}" for msg in recovered.values())
        alerts.append(("✅ NAS 건강 정상 복귀", "아래 이상이 해소됐어요.\n" + body))
    for title, body in alerts:
        try:
            got = send(title, body, user=users.OWNER)
            if inspect.isawaitable(got):
                await got
        except Exception as e:  # noqa: BLE001 - 알림 실패가 점검을 실패로 만들면 안 됨
            log.warning("NAS 건강 알림 실패: %s", e)
    return {"issues": issues, "new": new, "recovered": recovered, "summary": summary}


def fmt(result: dict | None = None) -> str:
    """nas_health_status 도구용 표시. result가 없으면 저장된 활성 이상만 보여준다."""
    lim = thresholds()
    lines = ["# NAS 건강 상태"]
    if result is not None:
        s = result.get("summary") or {}
        lines.append(
            f"- {s.get('model') or 'NAS'} · CPU {s.get('cpu_pct', '?')}% · 메모리 {s.get('mem_pct', '?')}%"
            + (f" · 시스템 온도 {s['sys_temp']}°C" if s.get("sys_temp") is not None else "")
        )
        for v in s.get("volumes") or []:
            lines.append(f"- 볼륨 {v.get('name')}: {v.get('used_pct', '?')}% 사용 · {v.get('status') or '?'}")
        for d in s.get("disks") or []:
            lines.append(f"- 디스크 {d.get('name')}: {d.get('temp', '?')}°C · {d.get('status') or '?'} · SMART {d.get('smart') or '?'}")
        issues = result.get("issues") or {}
    else:
        issues = {k: v["message"] for k, v in active_issues().items()}
    if issues:
        lines.append("")
        lines.append("## ⚠️ 현재 이상")
        lines += [f"- {msg}" for msg in issues.values()]
    else:
        lines.append("- 이상 없음 ✅")
    lines.append(
        f"\n점검 간격 {interval_minutes():.0f}분 · 임계: 볼륨 {lim['volume_pct']:.0f}% · "
        f"디스크 {lim['disk_temp_c']:.0f}°C · 시스템 {lim['sys_temp_c']:.0f}°C"
        + ("" if enabled() else " · 알림 꺼짐(NAS_HEALTH_ALERTS=0)")
    )
    return "\n".join(lines)


async def loop(initial_delay: float = 120) -> None:
    """백그라운드: DSM 설정이 있을 때만 주기 점검한다."""
    await asyncio.sleep(initial_delay)
    while True:
        if enabled() and dsm.configured():
            try:
                res = await check_once()
                if res["new"] or res["recovered"]:
                    log.info("NAS 건강 점검: 새 이상 %d건, 복귀 %d건", len(res["new"]), len(res["recovered"]))
            except Exception as e:  # noqa: BLE001
                log.warning("NAS 건강 점검 실패: %s", e)
        await asyncio.sleep(interval_minutes() * 60)
