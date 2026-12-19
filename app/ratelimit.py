"""클라이언트 IP 추출과 로그인 실패 제한.

- ``client_ip``: 직접 연결한 상대가 ``TRUSTED_PROXIES``(쉼표 구분 IP/CIDR)에
  있을 때만 ``X-Forwarded-For`` 를 믿는다. 미설정이면 프록시 헤더를 무시하므로
  외부에서 헤더를 위조해 로그인 제한을 우회할 수 없다.
  역방향 프록시 뒤에서 운영한다면 프록시의 IP/CIDR 을 ``TRUSTED_PROXIES`` 에
  넣어야 실제 클라이언트 IP로 제한이 걸린다(안 넣으면 프록시 IP 하나로 뭉친다).
  ``PUBLIC_URL`` 기반 OAuth 주소(issuer/redirect)는 이 설정과 무관하게 그대로다.
- ``LoginLimiter``: IP 단위 + (IP, 계정) 단위 실패 횟수 제한에 더해, 계정 단위
  연속 실패가 쌓이면 잠금 시간이 점진적으로 길어진다(IP를 바꿔 가며 시도해도
  계정 잠금이 따라간다). 기록은 만료 정리와 키 개수 상한으로 메모리를 묶는다.
"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import deque
from typing import Any, Callable, Iterable

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _entries(value: str | Iterable[str] | None) -> list[str]:
    if value is None:
        from .config import settings

        value = settings.trusted_proxies
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(v).strip() for v in value if str(v).strip()]


def parse_trusted_proxies(
    value: str | Iterable[str] | None = None,
) -> tuple[Network, ...]:
    """TRUSTED_PROXIES 문자열을 네트워크 목록으로. 잘못된 항목은 신뢰하지 않는다(무시)."""
    nets: list[Network] = []
    for entry in _entries(value):
        try:
            nets.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return tuple(nets)


def invalid_trusted_proxies(value: str | Iterable[str] | None = None) -> list[str]:
    """파싱할 수 없는 TRUSTED_PROXIES 항목들 (기동 시 경고용)."""
    bad = []
    for entry in _entries(value):
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            bad.append(entry)
    return bad


def trusted_proxy_entries(value: str | Iterable[str] | None = None) -> list[str]:
    """유효한 항목만 정규화한 목록 (uvicorn forwarded_allow_ips 용)."""
    return [str(n) for n in parse_trusted_proxies(value)]


def is_trusted_proxy(ip: str, trusted: str | Iterable[str] | None = None) -> bool:
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return False
    return any(addr.version == net.version and addr in net for net in parse_trusted_proxies(trusted))


def _direct_host(request: Any) -> str:
    # Starlette Request
    client = getattr(request, "client", None)
    if client is not None:
        host = getattr(client, "host", None)
        if host:
            return str(host)
        if isinstance(client, (tuple, list)) and client:
            return str(client[0])
    # ASGI scope dict
    if isinstance(request, dict):
        client = request.get("client")
        if isinstance(client, (tuple, list)) and client:
            return str(client[0])
    return "?"


def _header(request: Any, name: str) -> str:
    headers = getattr(request, "headers", None)
    if headers is not None:
        try:
            value = headers.get(name)  # Starlette Headers 는 대소문자 무시
        except Exception:  # noqa: BLE001
            value = None
        if value:
            return str(value)
        if isinstance(headers, dict):  # 일반 dict 헤더
            for k, v in headers.items():
                if str(k).lower() == name:
                    return str(v)
        return ""
    if isinstance(request, dict):  # ASGI scope
        for k, v in request.get("headers") or []:
            if k.decode("latin-1").lower() == name:
                return v.decode("latin-1")
    return ""


def client_ip(request: Any, trusted: str | Iterable[str] | None = None) -> str:
    """실제 클라이언트 IP. 직접 연결 상대가 신뢰 프록시일 때만 X-Forwarded-For 인정.

    XFF 체인은 오른쪽(가장 최근 프록시)부터 거슬러 올라가며 신뢰 프록시를
    건너뛰고, 처음 만나는 비신뢰 주소를 클라이언트로 본다. 그래서 클라이언트가
    체인 왼쪽에 가짜 IP를 끼워 넣어도 그 값은 쓰이지 않는다.
    """
    direct = _direct_host(request)
    nets = parse_trusted_proxies(trusted)
    if not nets or not is_trusted_proxy(direct, [str(n) for n in nets]):
        return direct
    forwarded = _header(request, "x-forwarded-for")
    if not forwarded:
        return direct
    chain = [part.strip() for part in forwarded.split(",") if part.strip()]
    if not chain:
        return direct
    for part in chain:  # 하나라도 IP가 아니면 헤더 전체를 믿지 않는다
        try:
            ipaddress.ip_address(part)
        except ValueError:
            return direct
    for part in reversed(chain):
        if not is_trusted_proxy(part, [str(n) for n in nets]):
            return part
    return chain[0]  # 전부 신뢰 프록시면 가장 왼쪽이 원래 클라이언트


class LoginLimiter:
    """로그인 실패 제한기.

    - IP 단위: ``window`` 초 안에 ``limit`` 번 실패하면 막힌다 (기존 동작).
    - (IP, 계정) 단위: 같은 제한을 쌍으로도 적용한다.
    - 계정 단위: 연속 실패가 ``account_limit`` 에 닿으면 ``base_lock`` 초 잠기고,
      실패가 이어질수록 잠금이 2배씩 ``max_lock`` 까지 길어진다.
      성공하면 계정 연속 실패와 (IP, 계정) 기록이 지워진다(IP 기록은 유지).
    """

    def __init__(
        self,
        limit: int = 10,
        window: float = 600.0,
        *,
        account_limit: int | None = None,
        base_lock: float = 300.0,
        max_lock: float = 3600.0,
        max_keys: int = 10000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.limit = max(1, int(limit))
        self.window = float(window)
        self.account_limit = max(1, int(account_limit)) if account_limit else self.limit
        self.base_lock = float(base_lock)
        self.max_lock = float(max_lock)
        self.max_keys = max(1, int(max_keys))
        self._clock = clock
        self._lock = threading.Lock()
        self._by_ip: dict[str, deque[float]] = {}
        self._by_pair: dict[tuple[str, str], deque[float]] = {}
        # 계정 → {"fails": 연속 실패 수, "locked_until": 시각, "last": 마지막 실패}
        self._by_account: dict[str, dict[str, float]] = {}

    # ---- 내부 정리 -------------------------------------------------------

    @staticmethod
    def _key_ip(ip: str) -> str:
        return (ip or "?").strip().lower() or "?"

    @staticmethod
    def _key_account(account: str) -> str:
        return (account or "").strip().casefold()

    def _prune_queue(self, q: deque[float], now: float) -> None:
        while q and now - q[0] >= self.window:
            q.popleft()

    def _prune(self, now: float) -> None:
        for store in (self._by_ip, self._by_pair):
            for key in list(store):
                self._prune_queue(store[key], now)
                if not store[key]:
                    del store[key]
        for account in list(self._by_account):
            rec = self._by_account[account]
            if rec["locked_until"] <= now and now - rec["last"] >= self.window:
                del self._by_account[account]

    def _cap(self, store: dict) -> None:
        """키 개수 상한. 넘치면 가장 오래된 기록부터 버린다."""
        while len(store) > self.max_keys:
            oldest = min(
                store,
                key=lambda k: store[k][0] if isinstance(store[k], deque) and store[k]
                else store[k].get("last", 0.0) if isinstance(store[k], dict) else 0.0,
            )
            del store[oldest]

    def _queue_retry(self, q: deque[float] | None, now: float) -> float:
        if not q:
            return 0.0
        self._prune_queue(q, now)
        if len(q) < self.limit:
            return 0.0
        return max(0.0, q[0] + self.window - now)

    # ---- 공개 API --------------------------------------------------------

    def retry_after(self, ip: str, account: str = "") -> float:
        """지금 막혀 있으면 풀리기까지 남은 초, 아니면 0."""
        now = self._clock()
        ip_key = self._key_ip(ip)
        account_key = self._key_account(account)
        with self._lock:
            self._prune(now)
            waits = [self._queue_retry(self._by_ip.get(ip_key), now)]
            if account_key:
                waits.append(self._queue_retry(self._by_pair.get((ip_key, account_key)), now))
                rec = self._by_account.get(account_key)
                if rec and rec["locked_until"] > now:
                    waits.append(rec["locked_until"] - now)
            return max(waits)

    def is_blocked(self, ip: str, account: str = "") -> bool:
        return self.retry_after(ip, account) > 0

    # 기존 코드의 이름과 호환
    def too_many(self, ip: str, account: str = "") -> bool:
        return self.is_blocked(ip, account)

    def record_failure(self, ip: str, account: str = "") -> float:
        """실패 1건 기록. 기록 후 막혀 있으면 남은 초를 돌려준다."""
        now = self._clock()
        ip_key = self._key_ip(ip)
        account_key = self._key_account(account)
        with self._lock:
            self._prune(now)
            # deque 상한: 제한 판정에 필요한 만큼만 보관한다
            self._by_ip.setdefault(ip_key, deque(maxlen=self.limit)).append(now)
            if account_key:
                self._by_pair.setdefault((ip_key, account_key), deque(maxlen=self.limit)).append(now)
                rec = self._by_account.setdefault(
                    account_key, {"fails": 0.0, "locked_until": 0.0, "last": 0.0}
                )
                if rec["locked_until"] <= now and now - rec["last"] >= self.window:
                    rec["fails"] = 0.0  # 오래 조용했으면 연속 실패 초기화
                rec["fails"] += 1
                rec["last"] = now
                if rec["fails"] >= self.account_limit:
                    over = int(rec["fails"]) - self.account_limit
                    lock_for = min(self.max_lock, self.base_lock * (2 ** min(over, 16)))
                    rec["locked_until"] = max(rec["locked_until"], now + lock_for)
            self._cap(self._by_ip)
            self._cap(self._by_pair)
            self._cap(self._by_account)
        return self.retry_after(ip, account)

    def record_success(self, ip: str, account: str = "", *, clear_ip: bool = False) -> None:
        """성공 시 계정 연속 실패·(IP, 계정) 기록 초기화. IP 기록은 기본 유지."""
        ip_key = self._key_ip(ip)
        account_key = self._key_account(account)
        with self._lock:
            if account_key:
                self._by_pair.pop((ip_key, account_key), None)
                self._by_account.pop(account_key, None)
            if clear_ip:
                self._by_ip.pop(ip_key, None)
                for key in [k for k in self._by_pair if k[0] == ip_key]:
                    del self._by_pair[key]

    def clear(self) -> None:
        """모든 기록 삭제 (테스트·관리용)."""
        with self._lock:
            self._by_ip.clear()
            self._by_pair.clear()
            self._by_account.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._by_ip) + len(self._by_pair) + len(self._by_account)
