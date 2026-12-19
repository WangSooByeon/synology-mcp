"""시놀로지 DSM Web API로 NAS 상태·도커(Container Manager) 조회.

- 상태: SYNO.Core.System / SYNO.Core.System.Utilization / SYNO.Storage.CGI.Storage
- 도커: SYNO.Docker.Container (list/restart) / SYNO.Docker.Container.Log (get)
        / SYNO.Docker.Container.Resource (get) / SYNO.Docker.Project (list)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import ssl
from urllib.parse import urlparse

import httpx

from .config import settings

log = logging.getLogger(__name__)

DOCKER_CONTAINER_API = "SYNO.Docker.Container"
DOCKER_LOG_API = "SYNO.Docker.Container.Log"
DOCKER_RESOURCE_API = "SYNO.Docker.Container.Resource"
DOCKER_PROJECT_API = "SYNO.Docker.Project"


class DsmError(RuntimeError):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def configured() -> bool:
    return bool(settings.dsm_url and settings.dsm_user and settings.dsm_password)


class DSM:
    def __init__(self) -> None:
        self.sid: str | None = None

    _fp_checked = False

    async def _check_fingerprint(self) -> None:
        """DSM_CERT_FINGERPRINT(sha256, 콜론 허용)가 있으면 인증서 지문을 고정 검증한다."""
        fp = (getattr(settings, "dsm_cert_fingerprint", "") or "").replace(":", "").lower()
        if not fp or DSM._fp_checked:
            return
        u = urlparse(settings.dsm_url)
        if u.scheme != "https":
            raise DsmError("인증서 지문 고정은 https DSM_URL 에서만 쓸 수 있어요.")

        def _fetch() -> str:
            ctx = ssl._create_unverified_context()
            with ctx.wrap_socket(__import__("socket").create_connection((u.hostname, u.port or 443), timeout=10),
                                 server_hostname=u.hostname) as sock:
                der = sock.getpeercert(binary_form=True)
            return hashlib.sha256(der).hexdigest()

        got = await asyncio.to_thread(_fetch)
        if got != fp:
            raise DsmError("DSM 인증서 지문이 설정값과 달라요. 중간자 공격이거나 인증서가 바뀐 거예요.")
        DSM._fp_checked = True

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=settings.dsm_url, timeout=15, verify=settings.dsm_verify_ssl)

    async def _login(self, c: httpx.AsyncClient) -> str:
        if not configured():
            raise DsmError("DSM_URL / DSM_USER / DSM_PASSWORD 를 .env 에 설정해야 NAS 상태를 볼 수 있어요.")
        await self._check_fingerprint()
        # 비밀번호가 URL 쿼리(로그)에 남지 않게 POST 본문으로 보낸다
        r = await c.post(
            "/webapi/entry.cgi",
            data={
                "api": "SYNO.API.Auth",
                "version": "6",
                "method": "login",
                "account": settings.dsm_user,
                "passwd": settings.dsm_password,
                "session": "naver-mcp",
                "format": "sid",
            },
        )
        d = r.json()
        if not d.get("success"):
            code = (d.get("error") or {}).get("code")
            hint = {400: "아이디/비밀번호 확인", 403: "2단계 인증이 켜진 계정은 안 돼요", 407: "IP 차단됨"}.get(code, "")
            raise DsmError(f"DSM 로그인 실패 (코드 {code}) {hint}", code=code)
        self.sid = d["data"]["sid"]
        return self.sid

    async def call(self, api: str, method: str, version: int = 1, *, post: bool = False, **params) -> dict:
        async with self._client() as c:
            for attempt in (1, 2):
                sid = self.sid or await self._login(c)
                fields = {"api": api, "version": str(version), "method": method, "_sid": sid, **params}
                if post:
                    r = await c.post("/webapi/entry.cgi", data=fields)
                else:
                    r = await c.get("/webapi/entry.cgi", params=fields)
                try:
                    d = r.json()
                except ValueError as e:
                    raise DsmError(f"{api}.{method}: DSM 응답을 읽지 못했어요 (URL·방화벽 확인)") from e
                if d.get("success"):
                    return d.get("data") or {}
                code = (d.get("error") or {}).get("code")
                if code in (106, 107, 119) and attempt == 1:  # 세션 만료 → 재로그인
                    self.sid = None
                    continue
                raise DsmError(f"{api}.{method} 실패 (코드 {code})", code=code)
        raise DsmError("알 수 없는 오류")


dsm = DSM()


def _gb(b) -> float:
    try:
        return int(b) / 1024**3
    except (TypeError, ValueError):
        return 0.0


async def status() -> dict:
    out: dict = {}
    errors = []
    for key, api, method, ver in (
        ("system", "SYNO.Core.System", "info", 1),
        ("util", "SYNO.Core.System.Utilization", "get", 1),
        ("storage", "SYNO.Storage.CGI.Storage", "load_info", 1),
    ):
        try:
            out[key] = await dsm.call(api, method, ver)
        except DsmError as e:
            if "로그인" in str(e) or "설정해야" in str(e):
                raise
            errors.append(str(e))
    out["errors"] = errors
    return out


def summarize(d: dict) -> dict:
    """관리 API 응답용으로 상태를 작은 dict 로 줄인다."""
    s = d.get("system") or {}
    u = d.get("util") or {}
    cpu = u.get("cpu") or {}
    mem = u.get("memory") or {}
    st = d.get("storage") or {}
    cpu_pct = sum(int(cpu.get(k, 0) or 0) for k in ("user_load", "system_load", "other_load"))
    volumes = []
    for v in st.get("volumes", []) or []:
        size = v.get("size") or {}
        total, used = _gb(size.get("total")), _gb(size.get("used"))
        volumes.append({
            "name": v.get("display_name") or v.get("id") or "",
            "total_gb": round(total, 1),
            "used_gb": round(used, 1),
            "used_pct": round(used / total * 100) if total else None,
            "status": v.get("status") or "",
        })
    disks = [
        {
            "name": disk.get("longName") or disk.get("name") or "",
            "model": (disk.get("model") or "").strip(),
            "temp": disk.get("temp"),
            "status": disk.get("status") or "",
            "smart": disk.get("smart_status") or "",
        }
        for disk in (st.get("disks", []) or [])
    ]
    return {
        "model": s.get("model") or "",
        "firmware": s.get("firmware_ver") or "",
        "up_time": s.get("up_time") or "",
        "sys_temp": s.get("sys_temp"),
        "cpu_pct": cpu_pct,
        "mem_pct": mem.get("real_usage"),
        "volumes": volumes,
        "disks": disks,
        "errors": list(d.get("errors") or []),
    }


def fmt(d: dict) -> str:
    lines = ["# NAS 상태"]
    s = d.get("system") or {}
    if s:
        up = s.get("up_time", "")
        lines.append(
            f"- 모델: {s.get('model', '?')} · DSM {s.get('firmware_ver', '?')} · 가동 {up}"
            + (f" · 시스템 온도 {s['sys_temp']}°C" if s.get("sys_temp") is not None else "")
        )
    u = d.get("util") or {}
    if u:
        cpu = u.get("cpu") or {}
        mem = u.get("memory") or {}
        cpu_pct = sum(int(cpu.get(k, 0) or 0) for k in ("user_load", "system_load", "other_load"))
        mem_pct = mem.get("real_usage")
        lines.append(f"- CPU {cpu_pct}% · 메모리 {mem_pct}% 사용")
    st = d.get("storage") or {}
    for v in st.get("volumes", []) or []:
        size = v.get("size") or {}
        total, used = _gb(size.get("total")), _gb(size.get("used"))
        pct = f"{used / total * 100:.0f}%" if total else "?"
        lines.append(
            f"- 볼륨 {v.get('display_name') or v.get('id')}: {used:,.0f}/{total:,.0f} GB ({pct}) · 상태 {v.get('status', '?')}"
        )
    for disk in st.get("disks", []) or []:
        lines.append(
            f"- 디스크 {disk.get('longName') or disk.get('name')}: {disk.get('model', '').strip()} · "
            f"{disk.get('temp', '?')}°C · 상태 {disk.get('status', '?')} · SMART {disk.get('smart_status', '?')}"
        )
    if d.get("errors"):
        lines.append("_일부 정보 못 가져옴: " + "; ".join(d["errors"]) + "_")
    return "\n".join(lines)


# ---- 도커 (Container Manager) -------------------------------------------------


def explain_docker_error(e: DsmError) -> str:
    code = getattr(e, "code", None)
    if code in (102, 103, 104):
        return "Container Manager(도커) 패키지가 설치돼 있지 않거나 이 DSM 이 API를 제공하지 않아요."
    if code == 105:
        return "이 DSM 계정에 관리자 권한이 없어요 (administrators 그룹 확인)."
    if code in (114, 120):
        return "전달한 이름·파라미터가 올바르지 않아요."
    if code == 1301:
        return "컨테이너가 시작되지 못했어요 (Container Manager → 로그 확인)."
    return str(e)


def _norm_container(c: dict) -> dict:
    if not isinstance(c, dict):
        return {}
    state = c.get("State") if isinstance(c.get("State"), dict) else {}
    labels = c.get("Labels") if isinstance(c.get("Labels"), dict) else {}
    health_raw = state.get("Health") if isinstance(state.get("Health"), dict) else {}
    running = state.get("Running")
    coarse = str(c.get("status") or "").lower()
    if running is None:
        running = coarse == "running"
    return {
        "id": c.get("id") or "",
        "name": c.get("name") or "",
        "image": c.get("image") or "",
        "status": coarse or ("running" if running else "stopped"),
        "running": bool(running),
        "state": state.get("Status") or "",
        "health": health_raw.get("Status") or "",
        "up_status": c.get("up_status") or "",
        "exit_code": state.get("ExitCode"),
        "started_at": state.get("StartedAt") or "",
        "project": labels.get("com.docker.compose.project") or "",
        "service": labels.get("com.docker.compose.service") or "",
    }


async def containers() -> list[dict]:
    """Container Manager 컨테이너 전체(멈춘 것 포함). 환경변수(비밀 포함 가능)는 버리고 필요한 필드만 남긴다."""
    if not configured():
        raise DsmError("DSM_URL / DSM_USER / DSM_PASSWORD 를 설정해야 도커 상태를 볼 수 있어요.")
    data = None
    last_err: DsmError | None = None
    # DSM 7.4 는 requestFormat=JSON 이라 문자열 값을 따옴표로 감싸야 한다("all"). 옛 DSM 은 그냥 all.
    for type_val in (json.dumps("all"), "all"):
        try:
            data = await dsm.call(DOCKER_CONTAINER_API, "list", 1, limit=-1, offset=0, type=type_val)
            break
        except DsmError as e:
            last_err = e
            if e.code not in (114, 120):
                raise
    if data is None:
        raise last_err or DsmError("컨테이너 목록을 가져오지 못했어요.")
    raw = data.get("containers") or []
    norm = [x for x in (_norm_container(c) for c in raw) if x and x.get("name")]
    return sorted(norm, key=lambda x: x["name"].lower())


async def container_resources() -> dict[str, dict]:
    """컨테이너별 CPU·메모리 사용량. 실패하면 빈 dict."""
    try:
        data = await dsm.call(DOCKER_RESOURCE_API, "get", 1)
    except DsmError as e:
        log.info("컨테이너 자원 조회 실패: %s", e)
        return {}
    out: dict[str, dict] = {}
    for r in data.get("resources") or []:
        if isinstance(r, dict) and r.get("name"):
            out[r["name"]] = {
                "cpu": float(r.get("cpu") or 0),
                "memory": int(r.get("memory") or 0),
                "memory_percent": float(r.get("memoryPercent") or 0),
            }
    return out


def _norm_projects(data) -> list[dict]:
    raw = data
    if isinstance(raw, dict):
        for k in ("projects", "list"):
            if k in raw:
                raw = raw[k]
                break
    items = list(raw.values()) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    out = []
    for p in items:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        out.append({
            "id": p.get("id") or "",
            "name": p.get("name") or "",
            "status": str(p.get("status") or p.get("state") or "").lower(),
            "path": p.get("path") or p.get("share_path") or "",
            "containers": list(p.get("containerIds") or p.get("container_ids") or p.get("containers") or []),
        })
    return sorted(out, key=lambda x: x["name"].lower())


async def projects() -> list[dict]:
    data = await dsm.call(DOCKER_PROJECT_API, "list", 1)
    return _norm_projects(data)


async def container_logs(name: str, lines: int = 50, keyword: str = "", level: str = "") -> list[dict]:
    """최근 로그 (최신이 앞). lines 최대 500."""
    if not str(name or "").strip():
        raise DsmError("컨테이너 이름이 필요해요.")
    base = {
        "from": "",
        "to": "",
        "level": level or "",
        "keyword": keyword or "",
        "sort_dir": "DESC",
        "offset": 0,
        "limit": max(1, min(int(lines or 50), 500)),
    }
    data = None
    last: DsmError | None = None
    for name_val in (json.dumps(name), name):
        try:
            data = await dsm.call(DOCKER_LOG_API, "get", 1, name=name_val, **base)
            break
        except DsmError as e:
            last = e
            if e.code not in (114, 120):
                raise
    if data is None:
        raise last or DsmError("컨테이너 로그를 가져오지 못했어요.")
    logs = data.get("logs") or []
    return [
        {"created": entry.get("created") or "", "stream": entry.get("stream") or "",
         "text": entry.get("text") or ""}
        for entry in logs
        if isinstance(entry, dict)
    ]


async def restart_container(name: str) -> dict:
    """컨테이너 재시작. 확인(confirmed)은 호출자(도구)에서 먼저 받는다."""
    if not str(name or "").strip():
        raise DsmError("컨테이너 이름이 필요해요.")
    data = await dsm.call(DOCKER_CONTAINER_API, "restart", 1, post=True, name=json.dumps(name))
    return data if isinstance(data, dict) else {}


def fmt_containers(cons: list[dict], projects: list[dict] | None = None,
                   resources: dict[str, dict] | None = None) -> str:
    if not cons:
        return "도커 컨테이너가 없어요."
    running = sum(1 for c in cons if c.get("running"))
    lines = [f"# 도커 컨테이너 {len(cons)}개 (실행 {running} · 중지 {len(cons) - running})"]
    res = resources or {}
    for c in cons:
        bits = [f"{'🟢' if c.get('running') else '⚪'} {c['name']}"]
        if c.get("up_status"):
            bits.append(c["up_status"])
        if c.get("health"):
            bits.append(f"건강 {c['health']}")
        if c.get("project"):
            bits.append(f"프로젝트 {c['project']}")
        if c.get("image"):
            bits.append(c["image"])
        r = res.get(c["name"])
        if r:
            bits.append(f"CPU {r.get('cpu', 0):.1f}% · 메모리 {r.get('memory_percent', 0):.1f}%")
        lines.append("- " + " · ".join(bits))
    if projects:
        lines.append("")
        lines.append(f"## 프로젝트 ({len(projects)})")
        for p in projects:
            lines.append(
                f"- {p['name']}: {p.get('status') or '?'}"
                + (f" · {p['path']}" if p.get("path") else "")
                + (f" · 컨테이너 {len(p['containers'])}개" if p.get("containers") else "")
            )
    return "\n".join(lines)


def fmt_overview(st_data: dict | None, cons: list[dict] | None, projects: list[dict] | None = None,
                 services: list[str] | None = None, errors: list[str] | None = None) -> str:
    lines = ["# NAS 한눈에"]
    if st_data is not None:
        sm = summarize(st_data)
        lines.append(
            f"- {sm['model'] or 'NAS'} · DSM {sm['firmware'] or '?'} · 가동 {sm['up_time'] or '?'}"
            + (f" · 온도 {sm['sys_temp']}°C" if sm.get("sys_temp") is not None else "")
        )
        lines.append(f"- CPU {sm['cpu_pct']}% · 메모리 {sm['mem_pct']}%")
        for v in sm["volumes"]:
            lines.append(
                f"- 볼륨 {v['name']}: {v['used_gb']:,.0f}/{v['total_gb']:,.0f} GB ({v['used_pct']}%) · {v['status']}"
            )
        for d in sm["disks"]:
            lines.append(f"- 디스크 {d['name']}: {d['temp']}°C · {d['status']} · SMART {d['smart']}")
    else:
        lines.append("- 시스템 상태: 못 가져옴")
    lines.append("")
    if cons is not None:
        running = sum(1 for c in cons if c.get("running"))
        lines.append(f"## 도커: {len(cons)}개 (실행 {running} · 중지 {len(cons) - running})")
        for c in cons:
            extra = c.get("up_status") or c.get("health") or ("실행 중" if c.get("running") else "중지")
            lines.append(
                f"- {'🟢' if c.get('running') else '⚪'} {c['name']} · {extra}"
                + (f" · {c['project']}" if c.get("project") else "")
            )
        if projects:
            lines.append("- 프로젝트: " + ", ".join(f"{p['name']}({p.get('status') or '?'})" for p in projects))
    else:
        lines.append("## 도커: 못 가져옴")
    if services:
        lines.append("")
        lines.append("## 주요 서비스 연결")
        lines += [f"- {s}" for s in services]
    if errors:
        lines.append("")
        lines.append("_일부 정보 못 가져옴: " + "; ".join(errors) + "_")
    return "\n".join(lines)
