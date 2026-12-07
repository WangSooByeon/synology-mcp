"""시놀로지 DSM Web API로 NAS 상태 조회 (CPU·메모리·디스크·온도)."""

from __future__ import annotations

import logging

import httpx

from .config import settings

log = logging.getLogger(__name__)


class DsmError(RuntimeError):
    pass


class DSM:
    def __init__(self) -> None:
        self.sid: str | None = None

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=settings.dsm_url, timeout=15, verify=settings.dsm_verify_ssl)

    async def _login(self, c: httpx.AsyncClient) -> str:
        if not (settings.dsm_url and settings.dsm_user and settings.dsm_password):
            raise DsmError("DSM_URL / DSM_USER / DSM_PASSWORD 를 .env 에 설정해야 NAS 상태를 볼 수 있어요.")
        r = await c.get(
            "/webapi/entry.cgi",
            params={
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
            raise DsmError(f"DSM 로그인 실패 (코드 {code}) {hint}")
        self.sid = d["data"]["sid"]
        return self.sid

    async def call(self, api: str, method: str, version: int = 1, **params) -> dict:
        async with self._client() as c:
            for attempt in (1, 2):
                sid = self.sid or await self._login(c)
                r = await c.get(
                    "/webapi/entry.cgi",
                    params={"api": api, "version": str(version), "method": method, "_sid": sid, **params},
                )
                d = r.json()
                if d.get("success"):
                    return d.get("data") or {}
                code = (d.get("error") or {}).get("code")
                if code in (106, 107, 119) and attempt == 1:  # 세션 만료 → 재로그인
                    self.sid = None
                    continue
                raise DsmError(f"{api}.{method} 실패 (코드 {code})")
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
