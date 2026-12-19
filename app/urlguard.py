"""SSRF 방어 공용 모듈: 집 안 네트워크(사설 IP·localhost 등)로 나가는 요청을 막는다.

extract(본문 읽기), browser(헤드리스 Chromium), downloads(파일 받기),
webcontrol(브라우저 조작), oauth(CIMD 문서 읽기)가 모두 이 검사를 쓴다.
리다이렉트는 단계마다 다시 검사한다(guarded_stream).

한계 — DNS 리바인딩(TOCTOU):
검사 시점에 공인 IP로 풀리던 이름이 실제 연결 시점에는 사설 IP로 풀리도록
DNS 답을 바꿔치기하면 이 검사만으로는 막지 못한다. 리다이렉트마다 재검사하고
DNS 결과 캐시를 짧게(60초) 유지해 창을 줄일 뿐이다. 연결할 IP를 검사 결과로
고정(pinning)하면 TLS SNI·인증서 검증과 충돌해 하지 않는다. 따라서 이 모듈은
'실수/단순 공격으로 NAS 내부에 닿는 것'을 막는 층이지, 작정한 공격자에 대한
완전한 방어는 아니다.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from urllib.parse import urljoin, urlsplit

import httpx

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_SENSITIVE_HEADERS = {"authorization", "cookie"}
_DNS_CACHE_TTL_S = 60.0
_dns_cache: dict[str, tuple[float, bool]] = {}
_dns_lock = threading.Lock()


class BlockedUrlError(ValueError):
    """사설망 주소이거나 허용되지 않은 scheme이라 요청을 막았다."""


class ResponseTooLargeError(ValueError):
    """응답 본문이 상한을 넘었다."""


def _resolves_private(host: str) -> bool:
    """호스트 이름이 사설/비공인 IP로 풀리는지. 짧은 TTL 캐시(리바인딩 창 축소)."""
    now = time.monotonic()
    with _dns_lock:
        hit = _dns_cache.get(host)
        if hit and now - hit[0] < _DNS_CACHE_TTL_S:
            return hit[1]
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False  # 못 찾는 주소는 어차피 연결이 안 된다 (require_resolvable 검사는 별도)
    blocked = any(not ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)
    with _dns_lock:
        if len(_dns_cache) > 512:
            _dns_cache.clear()
        _dns_cache[host] = (now, blocked)
    return blocked


def host_blocked(host: str) -> bool:
    """이 호스트로 요청하면 안 되는지 (사설 IP, localhost, 집 안 이름 등)."""
    h = (host or "").strip("[]").lower().rstrip(".")
    if not h or h == "localhost" or h.endswith((".localhost", ".local", ".lan", ".internal", ".home.arpa")):
        return True
    try:
        return not ipaddress.ip_address(h).is_global
    except ValueError:
        pass
    if "." not in h:  # 'nas', 'router' 같은 집 안 이름 (2130706433 같은 숫자 IP 표기도 여기 걸린다)
        return True
    return _resolves_private(h)


def check_url(url: str, schemes: tuple[str, ...] = ("http", "https"), require_resolvable: bool = False) -> str:
    """URL이 요청해도 되는 공인 주소인지 검사하고 그대로 돌려준다. 아니면 BlockedUrlError.

    require_resolvable=True 면 DNS로 찾을 수 없는 이름도 막는다(다운로드처럼
    시작 전에 바로 알려 주는 게 좋은 경우).
    """
    url = (url or "").strip()
    parts = urlsplit(url)
    if parts.scheme.lower() not in schemes:
        raise BlockedUrlError(f"{'·'.join(schemes)} 주소만 열 수 있어요.")
    if parts.username or parts.password:
        raise BlockedUrlError("아이디·비밀번호가 들어간 주소는 열 수 없어요.")
    host = parts.hostname or ""
    if host_blocked(host):
        raise BlockedUrlError("집 안 네트워크(공유기·NAS 관리 화면 등) 주소는 열 수 없어요. 인터넷 사이트만 돼요.")
    if require_resolvable:
        try:
            ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            try:
                socket.getaddrinfo(host, parts.port or (443 if parts.scheme.lower() == "https" else 80))
            except OSError as e:
                raise BlockedUrlError(f"주소를 찾을 수 없어요: {host}") from e
    return url


async def check_url_async(url: str, schemes: tuple[str, ...] = ("http", "https")) -> str:
    """check_url의 비동기판 (DNS 조회가 이벤트 루프를 막지 않게 스레드에서)."""
    return await asyncio.to_thread(check_url, url, schemes)


@asynccontextmanager
async def guarded_stream(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict | None = None,
    schemes: tuple[str, ...] = ("http", "https"),
    max_redirects: int = 5,
    check: Callable[[str], None] | None = None,
) -> AsyncIterator[httpx.Response]:
    """GET 스트리밍. 리다이렉트를 직접 따라가며 단계마다 주소를 다시 검사한다.

    check를 주면 그 함수로 검사한다(예: downloads가 NasError로 바꿔 던지는 경우).
    호스트가 바뀌는 리다이렉트에서는 Authorization/Cookie 헤더를 떼어낸다.
    """
    current = url
    hdrs = dict(headers) if headers else None
    for hop in range(max_redirects + 1):
        if check is not None:
            await asyncio.to_thread(check, current)
        else:
            await asyncio.to_thread(check_url, current, schemes)
        async with client.stream("GET", current, headers=hdrs, follow_redirects=False) as r:
            location = r.headers.get("location")
            if r.status_code in _REDIRECT_STATUSES and location:
                if hop >= max_redirects:
                    raise BlockedUrlError("리다이렉트가 너무 많아요.")
                nxt = urljoin(current, location)
                if hdrs and urlsplit(nxt).hostname != urlsplit(current).hostname:
                    hdrs = {k: v for k, v in hdrs.items() if k.lower() not in _SENSITIVE_HEADERS}
                current = nxt
                continue
            yield r
            return


async def read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """응답 본문을 스트리밍으로 읽되 max_bytes를 넘으면 중단하고 ResponseTooLargeError.

    압축 해제된 크기 기준이라 gzip 폭탄도 상한에 걸린다.
    """
    declared = response.headers.get("content-length") or ""
    if declared.isdigit() and int(declared) > max_bytes:
        raise ResponseTooLargeError(f"응답이 너무 커요 (상한 {max_bytes:,}바이트).")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes(65536):
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(f"응답이 너무 커요 (상한 {max_bytes:,}바이트).")
        chunks.append(chunk)
    return b"".join(chunks)
