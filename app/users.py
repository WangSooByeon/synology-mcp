"""여러 사람이 같이 쓰기: 사람마다 아이디/비밀번호와 권한을 따로 둔다.

- 주인: .env 의 OWNER_ID / OWNER_PASSWORD 로 로그인 (또는 MCP_AUTH_TOKEN 비밀 주소). 모든 권한.
- 다른 사용자: /data/users.json 에 저장 (비밀번호는 scrypt 해시, 접속 토큰은 SHA-256 해시만).
  주인이 user_add 도구나 `docker exec naver-mcp python -m app.users add 아이디` 로 추가/삭제.
- 접속 토큰 평문은 발급한 그 순간 반환되는 User.token(transient)에만 있고 파일에는 남지 않는다.
  파일에서 읽은 사용자의 token 은 항상 빈 문자열이다.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import logging
import os
import sys
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import statefile
from .config import settings

log = logging.getLogger(__name__)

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
    "calendar": "캘린더 일정 보기 (CalDAV)",
    "admin": "사용자 추가/삭제",
}
DEFAULT_PERMS = ["research", "memory", "price"]


@dataclass
class User:
    name: str
    # transient: 발급 직후(또는 주인)에만 평문이 들어간다. 파일에는 token_hash 만 저장.
    token: str = field(default="", repr=False, compare=False)
    token_hash: str = ""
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


_lock = threading.RLock()  # _load 의 마이그레이션 저장이 잠금 안에서 다시 들어올 수 있게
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


# 파일에 저장하는 필드 화이트리스트 (token 평문은 절대 포함하지 않음)
_FIELDS = ("name", "token_hash", "perms", "password_hash", "ntfy_url", "telegram_chat_id",
           "devices", "created", "active")


def _record(u: User) -> dict:
    return {k: getattr(u, k) for k in _FIELDS}


def _str_list(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _from_record(raw: object) -> tuple[User, bool] | None:
    """저장 레코드 → User. 모르는 필드는 버리고, 옛 평문 token 은 해시로 바꾼다.

    반환 (User, 마이그레이션 필요 여부). 이름이 없는 레코드는 None.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"]:
        return None
    migrate = "token" in raw  # 평문 필드가 남아 있으면 파일을 다시 써서 지운다
    token_hash = raw.get("token_hash") if isinstance(raw.get("token_hash"), str) else ""
    if not token_hash and isinstance(raw.get("token"), str) and raw["token"]:
        token_hash = statefile.token_hash(raw["token"])
    created = raw.get("created")
    u = User(
        name=raw["name"],
        token_hash=token_hash,
        perms=_str_list(raw.get("perms")) if "perms" in raw else list(DEFAULT_PERMS),
        password_hash=raw.get("password_hash") if isinstance(raw.get("password_hash"), str) else "",
        ntfy_url=raw.get("ntfy_url") if isinstance(raw.get("ntfy_url"), str) else "",
        telegram_chat_id=raw.get("telegram_chat_id") if isinstance(raw.get("telegram_chat_id"), str) else "",
        devices=_str_list(raw.get("devices")),
        created=float(created) if isinstance(created, (int, float)) else time.time(),
        # active 가 bool 이 아니면 닫힌 쪽(비활성)으로 — 타입 이상으로 계정이 열리면 안 됨
        active=raw.get("active") if isinstance(raw.get("active"), bool) else "active" not in raw,
    )
    return u, migrate


def _load() -> dict[str, User]:
    """사용자 목록 읽기. 파일 손상 시 StateCorruptError (덮어쓰기 방지).

    옛 평문 token 이 있으면 해시로 마이그레이션해 파일을 다시 저장한다.
    이때 .bak 에는 평문이 남지 않게 백업을 만들지 않고 기존 .bak 도 지운다.
    """
    raw = statefile.load_json(_file(), list, expect=list, secret=True)
    users: dict[str, User] = {}
    migrate = False
    for item in raw:
        got = _from_record(item)
        if got is None:
            log.warning("users.json 의 잘못된 레코드를 건너뜀: %r", item)
            continue
        u, need = got
        users[u.name] = u
        migrate = migrate or need
    if migrate:
        with _lock:
            _save(users, backup=False)
            try:
                _file().with_name("users.json.bak").unlink(missing_ok=True)
            except OSError:
                pass
        log.info("users.json 접속 토큰을 해시 저장으로 마이그레이션함")
    return users


def _save(users: dict[str, User], *, backup: bool = True) -> None:
    statefile.save_json(_file(), [_record(u) for u in users.values()], secret=True, backup=backup)


def _issue_token(u: User) -> None:
    """새 접속 토큰 발급: 평문은 transient token 에만, 저장용 해시를 함께 채운다."""
    u.token = secrets.token_urlsafe(24)
    u.token_hash = statefile.token_hash(u.token)


def by_token(token: str) -> User | None:
    if not token:
        return None
    if settings.auth_token and hmac.compare_digest(token.encode(), settings.auth_token.encode()):
        return owner()
    digest = statefile.token_hash(token)
    for u in _load().values():
        if u.active and u.token_hash and hmac.compare_digest(digest, u.token_hash):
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
    """사용자를 추가하고 (User, 비밀번호)를 돌려준다. 비밀번호를 안 주면 만들어 준다.

    반환된 User.token 에만 접속 토큰 평문이 들어 있다 (파일에는 해시만 저장).
    """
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
        u = User(name=name, perms=perms, ntfy_url=ntfy_url.strip(),
                 telegram_chat_id=telegram_chat_id.strip(), password_hash=hash_password(password))
        _issue_token(u)
        users[name] = u
        _save(users)
    return u, password


def update(name: str, perms: list[str] | None = None, ntfy_url: str | None = None,
           telegram_chat_id: str | None = None, new_token: bool = False, new_password: str | None = None,
           devices: list[str] | None = None) -> User:
    """사용자 수정. new_token=True 면 반환된 User.token 에만 새 토큰 평문이 들어 있다."""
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
            _issue_token(u)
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
        u.token_hash = ""
        _save(users)
        return True


def all_users() -> list[User]:
    return [u for u in _load().values() if u.active]


def all_records() -> list[User]:
    """저장된 사용자 전부 (삭제해서 비활성된 기록도 포함). 관리 화면용."""
    return list(_load().values())


def reactivate(name: str) -> User:
    """삭제(비활성)된 사용자를 다시 켠다. 새 접속 토큰을 발급하고 기존 비밀번호는 그대로 둔다.

    새 토큰 평문은 반환된 User.token 에만 들어 있다 (이미 활성이면 빈 문자열).
    """
    with _lock:
        users = _load()
        u = users.get(name)
        if not u:
            raise ValueError("그 사용자가 없어요.")
        if u.active:
            return u
        u.active = True
        _issue_token(u)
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
