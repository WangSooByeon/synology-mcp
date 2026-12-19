"""여러 사람이 같이 쓰기: 사람마다 아이디/비밀번호와 권한을 따로 둔다.

- 주인: .env 의 OWNER_ID / OWNER_PASSWORD 로 로그인 (또는 MCP_AUTH_TOKEN 비밀 주소). 모든 권한.
- 다른 사용자: /data/users.json 에 저장 (비밀번호는 scrypt 해시). 주인이 user_add 도구나
  `docker exec naver-mcp python -m app.users add 아이디` 로 추가/삭제.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import os
import sys
import json
import re
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import settings

OWNER = "owner"

# 권한 묶음
PERMS = {
    "research": "네이버·웹 검색, 페이지 읽기, 유튜브",
    "memory": "자기 기억 저장/검색",
    "price": "자기 가격 추적·알림",
    "nas_files": "NAS 파일 찾기·읽기·저장",
    "notes": "내 노트(옵시디언 폴더) 보기·쓰기",
    "nas_status": "NAS 상태 보기",
    "photos": "NAS 사진 정리 (파일 이동)",
    "comments": "주인 네이버 계정으로 댓글 달기",
    "naver_login": "주인 네이버 로그인으로 페이지 읽기 (웹소설 등)",
    "gemini": "주인 API 키로 제미니에게 물어보기",
    "openrouter": "주인 OpenRouter 키로 다른 AI 모델에게 물어보기",
    "location": "위치 기록(Traccar) 보기 — 허용된 기기만",
    "browser": "NAS 브라우저 직접 조작 (사이트 열기·누르기·입력)",
    "claude": "카톡 챗봇에서 주인 키로 Claude 쓰기 (돈이 들어요)",
    "admin": "사용자 추가/삭제",
}
DEFAULT_PERMS = ["research", "memory", "price"]


@dataclass
class User:
    name: str
    token: str
    perms: list[str] = field(default_factory=lambda: list(DEFAULT_PERMS))
    password_hash: str = ""
    ntfy_url: str = ""
    telegram_chat_id: str = ""
    devices: list[str] = field(default_factory=list)  # 볼 수 있는 Traccar 기기 이름/ID (주인은 전부)
    created: float = field(default_factory=time.time)
    active: bool = True

    def can(self, perm: str) -> bool:
        if self.name == OWNER or perm in self.perms:
            return True
        return perm == "notes" and "nas_files" in self.perms  # NAS 파일 권한이면 노트도


_lock = threading.Lock()
current: contextvars.ContextVar[User | None] = contextvars.ContextVar("current_user", default=None)


def owner() -> User:
    return User(name=OWNER, token=settings.auth_token, perms=list(PERMS))


# ---- 비밀번호 ----------------------------------------------------------------

def hash_password(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


def gen_password() -> str:
    # 폰으로 치기 쉬운 형태: 단어 대신 소문자+숫자 12자 (헷갈리는 글자 제외)
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    return "".join(secrets.choice(alphabet) for _ in range(12))


def login(login_id: str, password: str) -> User | None:
    """아이디/비밀번호 확인. 주인 아이디면 .env 의 OWNER_PASSWORD 와 비교."""
    login_id = login_id.strip()
    if settings.owner_password and hmac.compare_digest(login_id.encode(), settings.owner_id.encode()):
        return owner() if hmac.compare_digest(password.encode(), settings.owner_password.encode()) else None
    u = get(login_id)
    if u and u.password_hash and check_password(password, u.password_hash):
        return u
    return None


def _file() -> Path:
    p = Path(settings.data_dir)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        p = Path("/tmp/naver-mcp")
        p.mkdir(parents=True, exist_ok=True)
    return p / "users.json"


def _load() -> dict[str, User]:
    try:
        raw = json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {u["name"]: User(**u) for u in raw}


def _save(users: dict[str, User]) -> None:
    f = _file()
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps([asdict(u) for u in users.values()], ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(f)


def by_token(token: str) -> User | None:
    if not token:
        return None
    if settings.auth_token and hmac.compare_digest(token.encode(), settings.auth_token.encode()):
        return owner()
    for u in _load().values():
        if u.active and hmac.compare_digest(token.encode(), u.token.encode()):
            return u
    return None


def me() -> User:
    """지금 요청한 사람. OAuth 로그인 토큰 → 비밀 주소 토큰 순으로 확인.
    인증 없이 띄운 개발/로컬(stdio) 모드에서는 주인으로 본다."""
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token

        tok = get_access_token()
    except ImportError:
        tok = None
    if tok and tok.subject:
        u = get(tok.subject)
        if u:
            return u
        raise PermissionError("삭제되었거나 없는 사용자예요.")
    return current.get() or owner()


def require(perm: str) -> User:
    u = me()
    if not u.can(perm):
        raise PermissionError(f"'{u.name}' 님은 이 기능({PERMS.get(perm, perm)}) 권한이 없어요. 주인에게 요청하세요.")
    return u


_NAME = re.compile(r"^[0-9A-Za-z가-힣_.-]{1,20}$")


def add(name: str, perms: list[str] | None = None, ntfy_url: str = "", telegram_chat_id: str = "",
        password: str = "") -> tuple[User, str]:
    """사용자를 추가하고 (User, 비밀번호)를 돌려준다. 비밀번호를 안 주면 만들어 준다."""
    name = name.strip()
    if not _NAME.match(name) or name in (OWNER, settings.owner_id):
        raise ValueError("아이디는 한글/영문/숫자 20자 이내로, 'owner'나 주인 아이디는 쓸 수 없어요.")
    password = password or gen_password()
    if len(password) < 8:
        raise ValueError("비밀번호는 8자 이상이어야 해요. 주인에게 8자 이상으로 다시 정해 달라고 물어보세요 (임의로 만들지 마세요).")
    perms = [p for p in (perms or DEFAULT_PERMS) if p in PERMS]
    with _lock:
        users = _load()
        if name in users and users[name].active:
            raise ValueError("이미 있는 이름이에요.")
        u = User(name=name, token=secrets.token_urlsafe(24), perms=perms, ntfy_url=ntfy_url.strip(),
                 telegram_chat_id=telegram_chat_id.strip(), password_hash=hash_password(password))
        users[name] = u
        _save(users)
    return u, password


def update(name: str, perms: list[str] | None = None, ntfy_url: str | None = None,
           telegram_chat_id: str | None = None, new_token: bool = False, new_password: str | None = None,
           devices: list[str] | None = None) -> User:
    with _lock:
        users = _load()
        u = users.get(name)
        if not u or not u.active:
            raise ValueError("그 사용자가 없어요.")
        if perms is not None:
            u.perms = [p for p in perms if p in PERMS]
        if ntfy_url is not None:
            u.ntfy_url = ntfy_url.strip()
        if telegram_chat_id is not None:
            u.telegram_chat_id = telegram_chat_id.strip()
        if new_token:
            u.token = secrets.token_urlsafe(24)
        if devices is not None:
            u.devices = [d.strip() for d in devices if d.strip()]
        if new_password is not None:
            if len(new_password) < 8:
                raise ValueError("비밀번호는 8자 이상이어야 해요. 주인에게 8자 이상으로 다시 정해 달라고 물어보세요 (임의로 만들지 마세요).")
            u.password_hash = hash_password(new_password)
        _save(users)
        return u


def remove(name: str) -> bool:
    with _lock:
        users = _load()
        u = users.get(name)
        if not u or not u.active:
            return False
        u.active = False
        u.token = ""
        _save(users)
        return True


def all_users() -> list[User]:
    return [u for u in _load().values() if u.active]


def all_records() -> list[User]:
    """저장된 사용자 전부 (삭제해서 비활성된 기록도 포함). 관리 화면용."""
    return list(_load().values())


def reactivate(name: str) -> User:
    """삭제(비활성)된 사용자를 다시 켠다. 새 접속 토큰을 발급하고 기존 비밀번호는 그대로 둔다."""
    with _lock:
        users = _load()
        u = users.get(name)
        if not u:
            raise ValueError("그 사용자가 없어요.")
        if u.active:
            return u
        u.active = True
        u.token = secrets.token_urlsafe(24)
        _save(users)
        return u


def get(name: str) -> User | None:
    if name == OWNER:
        return owner()
    u = _load().get(name)
    return u if u and u.active else None


# ---- 명령줄: docker exec naver-mcp python -m app.users add 엄마 -------------------

def _cli(argv: list[str]) -> int:
    usage = (
        "사용법:\n"
        "  python -m app.users list\n"
        "  python -m app.users add <아이디> [권한,권한...]\n"
        "  python -m app.users password <아이디>      (새 비밀번호 발급)\n"
        "  python -m app.users perms <아이디> <권한,권한...>\n"
        "  python -m app.users remove <아이디>\n"
        f"권한: {', '.join(PERMS)}  (기본: {', '.join(DEFAULT_PERMS)})"
    )
    if not argv:
        print(usage)
        return 1
    cmd, *rest = argv
    try:
        if cmd == "list":
            for u in all_users():
                print(f"{u.name}\t{','.join(u.perms)}")
        elif cmd == "add" and rest:
            perms = rest[1].split(",") if len(rest) > 1 else None
            u, pw = add(rest[0], perms)
            print(f"추가됨: 아이디 {u.name} / 비밀번호 {pw} / 권한 {','.join(u.perms)}")
        elif cmd == "password" and rest:
            pw = gen_password()
            update(rest[0], new_password=pw)
            print(f"{rest[0]} 새 비밀번호: {pw}")
        elif cmd == "perms" and len(rest) == 2:
            u = update(rest[0], perms=rest[1].split(","))
            print(f"{u.name} 권한: {','.join(u.perms)}")
        elif cmd == "remove" and rest:
            print("삭제됨" if remove(rest[0]) else "없는 사용자")
        else:
            print(usage)
            return 1
    except ValueError as e:
        print(f"오류: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
