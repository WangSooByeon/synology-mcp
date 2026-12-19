"""JSON 상태 파일 공용 저장/로드 (users·invites·comments·runtime_config·사진 계획).

안전 원칙
- 저장은 같은 폴더 임시 파일 → fsync → os.replace 원자적 교체. 비밀 파일은 0o600.
- 덮어쓰기 전에 기존 정상 파일을 ``<이름>.bak`` 으로 남긴다 (권한도 동일하게).
- 기존 파일이 손상(JSON 파싱 불가·형태 불일치)이면 절대 덮어쓰지 않는다.
  손상본을 ``<이름>.corrupt-<시각>`` 으로 복사해 보존하고 StateCorruptError 를 낸다.
  빈 상태로 조용히 시작해 다음 저장에서 원본을 지워 버리는 사고를 막기 위함이다.
  복구는 사람이 .bak / .corrupt-* 를 보고 직접 한다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class StateCorruptError(RuntimeError):
    """상태 파일이 손상돼 읽을 수 없음. 원본은 그대로 두고 보존본만 만들었다."""


# ---- 토큰 해시 ---------------------------------------------------------------

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def token_hash(token: str) -> str:
    """접속/OAuth 토큰의 저장용 SHA-256 해시 (빈 토큰은 빈 문자열)."""
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_token_hash(value: object) -> bool:
    return isinstance(value, str) and bool(_HASH_RE.match(value))


# ---- 내부 도우미 -------------------------------------------------------------

def _preserve_corrupt(path: Path, secret: bool) -> Path | None:
    """손상 파일을 .corrupt-<ts> 로 복사해 보존한다 (원본은 건드리지 않음)."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    stamp = time.strftime("%Y%m%d%H%M%S")
    for suffix in ("", f"-{secrets.token_hex(2)}"):
        dest = path.with_name(f"{path.name}.corrupt-{stamp}{suffix}")
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if secret else 0o644)
        except FileExistsError:
            continue
        except OSError as e:
            log.warning("손상 상태 파일 보존 실패 %s: %s", path, e)
            return None
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return dest
    return None


def _corrupt(path: Path, secret: bool, why: str) -> StateCorruptError:
    kept = _preserve_corrupt(path, secret)
    msg = f"상태 파일이 손상됐어요: {path} ({why}). 원본은 덮어쓰지 않았으니"
    msg += f" 보존본 {kept} 와 .bak 를 확인해 복구하세요." if kept else " .bak 를 확인해 복구하세요."
    log.error(msg)
    return StateCorruptError(msg)


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:  # 교체 자체도 디스크에 남기기 (지원 안 하는 파일시스템이면 무시)
        dfd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


# ---- 공개 API ----------------------------------------------------------------

def load_json(path: Path, default: Any, *, expect: type | None = None, secret: bool = False) -> Any:
    """JSON 상태 파일 읽기. 없으면 default(호출 가능하면 호출한 값).

    손상됐거나 expect 형태가 아니면 보존본을 만들고 StateCorruptError.
    """
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return default() if callable(default) else default
    except OSError as e:
        raise StateCorruptError(f"상태 파일을 읽을 수 없어요: {path} ({e})") from e
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise _corrupt(path, secret, f"JSON 파싱 실패: {e}") from e
    if expect is not None and not isinstance(data, expect):
        raise _corrupt(path, secret, f"최상위 형태가 {expect.__name__} 가 아님")
    return data


def save_json(path: Path, data: Any, *, secret: bool = False, backup: bool = True, indent: int | None = 1) -> None:
    """JSON 상태 파일 원자적 저장.

    기존 파일이 손상돼 있으면 덮어쓰지 않고 StateCorruptError.
    정상 기존 파일은 .bak 으로 남긴다 (backup=False 면 생략 — 평문 토큰
    마이그레이션처럼 옛 내용을 남기면 안 될 때 쓴다).
    """
    path = Path(path)
    mode = 0o600 if secret else 0o644
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        old = None
    except OSError as e:
        raise StateCorruptError(f"상태 파일을 확인할 수 없어요: {path} ({e})") from e
    if old is not None:
        try:
            json.loads(old.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            raise _corrupt(path, secret, f"덮어쓰기 전 확인에서 JSON 파싱 실패: {e}") from e
        if backup:
            _atomic_write(path.with_name(path.name + ".bak"), old, mode)
    payload = json.dumps(data, ensure_ascii=False, indent=indent).encode("utf-8")
    _atomic_write(path, payload, mode)
