"""데이터 백업/복원: DATA_DIR 상태 파일을 zip 으로 묶어 비밀번호로 암호화한다.

- export_backup(password, out_name=""): users.json·runtime_config.json 등 *.json,
  *.db/*.sqlite/*.sqlite3, photo_plans/*.json 중 존재하는 파일을 zip 으로 묶고
  PBKDF2-HMAC-SHA256(600,000회) + AES-256-GCM 으로 암호화해
  DATA_DIR/backups/<이름>.zip.enc 로 저장한다. (cryptography 패키지 필요)
- import_backup(path_or_name, password, confirmed=False):
  confirmed=False 면 복호화만 해서 내용 목록(미리보기)을 돌려주고 아무것도 바꾸지 않는다.
  confirmed=True 면 현재 데이터를 DATA_DIR/backups/pre-restore-<시각>/ 로 먼저 복사한 뒤 복원한다.
  복원 대상은 backups/ 안의 파일만 허용한다 (업로드한 백업은 먼저 backups/ 에 넣을 것).
- list_backups(): backups/ 안의 *.zip.enc 목록 (최신순).

안전 장치: 백업 이름·zip 내부 경로의 경로 탈출(../, 절대 경로, 심볼릭 링크) 차단,
복원 허용 목록(내보낼 때와 같은 패턴) 강제, manifest SHA-256 검증,
복원 중 실패하면 pre-restore 복사본으로 되돌리기 시도.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

from .config import settings

log = logging.getLogger(__name__)

MAGIC = b"SYNO-MCP-BACKUP-v1\n"
_PBKDF2_ITERATIONS = 600_000
_SALT_LEN = 16
_NONCE_LEN = 12
_MANIFEST = ".syno-mcp-manifest.json"
_MAX_ENTRIES = 10_000
_MAX_TOTAL_BYTES = 2 * 1024**3  # 복원 시 압축 해제 총량 상한 (zip bomb 방지)

# 백업/복원 대상 패턴: DATA_DIR 바로 아래 상태 파일 + 사진 계획
_TOP_SUFFIXES = (".json", ".db", ".sqlite", ".sqlite3")
_SUBDIR_PATTERNS = (("photo_plans", ".json"),)

_NAME_RE = re.compile(r"^[0-9A-Za-z가-힣][0-9A-Za-z가-힣._-]*$")


class BackupError(RuntimeError):
    """백업/복원 실패 (비밀번호 오류, 경로 탈출 시도, 손상된 파일 등)."""


# ---- 경로·이름 검증 ------------------------------------------------------------


def _data_dir() -> Path:
    return Path(settings.data_dir)


def _backups_dir(create: bool = False) -> Path:
    base = _data_dir()
    d = base / "backups"
    if create:
        d.mkdir(parents=True, exist_ok=True)
    # backups 가 심볼릭 링크로 DATA_DIR 밖을 가리키면 쓰지 않는다.
    if d.exists() and d.resolve().parent != base.resolve():
        raise BackupError("backups 폴더가 DATA_DIR 밖을 가리키고 있어 사용할 수 없어요.")
    return d


def _validate_out_name(out_name: str) -> str:
    """백업 파일 이름 검증·정규화. 경로 조각이 섞이면 거부하고 .zip.enc 로 끝맺는다."""
    name = (out_name or "").strip()
    if not name:
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        return f"backup-{stamp}.zip.enc"
    if "/" in name or "\\" in name or name in (".", "..") or ".." in name.split("."):
        raise BackupError("백업 이름에는 경로(/, ..)를 넣을 수 없어요. 파일 이름만 적어 주세요.")
    if not _NAME_RE.match(name):
        raise BackupError("백업 이름은 영문·숫자·한글·._- 로만 적어 주세요.")
    if name.endswith(".zip.enc"):
        return name
    if name.endswith(".zip"):
        return name + ".enc"
    if name.endswith(".enc"):
        return name[: -len(".enc")] + ".zip.enc"
    return name + ".zip.enc"


def _unique_path(d: Path, name: str) -> Path:
    """이미 있는 백업을 덮어쓰지 않게 -2, -3 … 을 붙인다."""
    candidate = d / name
    stem = name[: -len(".zip.enc")]
    n = 2
    while candidate.exists() or candidate.is_symlink():
        candidate = d / f"{stem}-{n}.zip.enc"
        n += 1
    return candidate


def _is_backup_target(rel: PurePosixPath) -> bool:
    """내보내기/복원 허용 목록에 드는 상대 경로인지."""
    if rel.name == _MANIFEST or rel.name.startswith("."):
        return False
    if len(rel.parts) == 1:
        return rel.suffix.lower() in _TOP_SUFFIXES
    if len(rel.parts) == 2:
        return any(rel.parts[0] == sub and rel.suffix.lower() == suf for sub, suf in _SUBDIR_PATTERNS)
    return False


def _collect() -> list[tuple[Path, str]]:
    """DATA_DIR 에서 백업할 (실제 경로, zip 안 이름) 목록. 심볼릭 링크는 건너뛴다."""
    base = _data_dir()
    out: list[tuple[Path, str]] = []
    if not base.is_dir():
        return out
    for p in sorted(base.iterdir()):
        if p.is_symlink() or not p.is_file():
            continue
        rel = PurePosixPath(p.name)
        if _is_backup_target(rel):
            out.append((p, p.name))
    for sub, _suf in _SUBDIR_PATTERNS:
        d = base / sub
        if d.is_symlink() or not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if p.is_symlink() or not p.is_file():
                continue
            rel = PurePosixPath(sub, p.name)
            if _is_backup_target(rel):
                out.append((p, rel.as_posix()))
    return out


# ---- 암호화 --------------------------------------------------------------------


def _crypto():
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    except ImportError as e:
        raise BackupError(
            "cryptography 패키지가 설치돼 있지 않아 백업을 암호화할 수 없어요. "
            "requirements 에 cryptography 를 추가하고 다시 배포해 주세요."
        ) from e
    return hashes, AESGCM, PBKDF2HMAC


def _check_password(password: Any) -> bytes:
    if not isinstance(password, str) or not password:
        raise BackupError("백업 비밀번호가 필요해요. 잊으면 복원할 수 없으니 따로 적어 두세요.")
    return password.encode("utf-8")


def _derive_key(password: bytes, salt: bytes, iterations: int) -> bytes:
    hashes, _aesgcm, pbkdf2 = _crypto()
    kdf = pbkdf2(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(password)


def _encrypt(plain: bytes, password: bytes) -> bytes:
    _hashes, aesgcm, _pbkdf2 = _crypto()
    salt = os.urandom(_SALT_LEN)
    nonce = os.urandom(_NONCE_LEN)
    key = _derive_key(password, salt, _PBKDF2_ITERATIONS)
    header = MAGIC + _PBKDF2_ITERATIONS.to_bytes(4, "big") + salt + nonce
    return header + aesgcm(key).encrypt(nonce, plain, header)


def _decrypt(blob: bytes, password: bytes) -> bytes:
    _hashes, aesgcm, _pbkdf2 = _crypto()
    head_len = len(MAGIC) + 4 + _SALT_LEN + _NONCE_LEN
    if len(blob) <= head_len or not blob.startswith(MAGIC):
        raise BackupError("이 파일은 synology-mcp 백업(.zip.enc) 형식이 아니에요.")
    iterations = int.from_bytes(blob[len(MAGIC): len(MAGIC) + 4], "big")
    if not (10_000 <= iterations <= 10_000_000):
        raise BackupError("백업 파일 머리말이 손상됐어요.")
    salt = blob[len(MAGIC) + 4: len(MAGIC) + 4 + _SALT_LEN]
    nonce = blob[len(MAGIC) + 4 + _SALT_LEN: head_len]
    key = _derive_key(password, salt, iterations)
    try:
        return aesgcm(key).decrypt(nonce, blob[head_len:], blob[:head_len])
    except Exception as e:  # noqa: BLE001 - InvalidTag 등: 비밀번호 오류/손상 구분 불가
        raise BackupError("비밀번호가 틀렸거나 백업 파일이 손상됐어요.") from e


# ---- zip 만들기/읽기 -------------------------------------------------------------


def _read_file_for_backup(path: Path) -> bytes:
    """SQLite 파일은 WAL 까지 반영된 일관 스냅샷으로, 나머지는 그대로 읽는다."""
    if path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
        tmp = None
        try:
            fd, tmp_name = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            tmp = Path(tmp_name)
            src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                dst = sqlite3.connect(tmp)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            return tmp.read_bytes()
        except sqlite3.Error:
            log.warning("SQLite 스냅샷 실패, 파일 그대로 백업: %s", path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return path.read_bytes()


def _make_zip(files: list[tuple[Path, str]]) -> tuple[bytes, list[dict]]:
    buf = io.BytesIO()
    infos: list[dict] = []
    payloads: list[tuple[str, bytes]] = []
    for path, arcname in files:
        data = _read_file_for_backup(path)
        payloads.append((arcname, data))
        infos.append(
            {"name": arcname, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        )
    manifest = {
        "app": "synology-mcp",
        "format": 1,
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": infos,
    }
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=1))
        for arcname, data in payloads:
            zf.writestr(arcname, data)
    return buf.getvalue(), infos


def _validate_entry(info: zipfile.ZipInfo) -> str:
    """zip 항목 이름 검증. 경로 탈출·절대 경로·심볼릭 링크·허용 목록 밖이면 거부."""
    name = info.filename
    if not name or name.endswith("/"):
        raise BackupError(f"백업 안에 폴더 항목이 있어요: {name!r}")
    if "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise BackupError(f"백업 안 경로가 올바르지 않아요: {name!r}")
    rel = PurePosixPath(name)
    if any(part in ("", ".", "..") for part in rel.parts):
        raise BackupError(f"백업 안 경로가 DATA_DIR 밖을 가리켜요: {name!r}")
    # unix 심볼릭 링크 항목 (외부 속성 상위 비트가 파일 형식)
    if (info.external_attr >> 16) & 0o170000 == 0o120000:
        raise BackupError(f"백업 안에 심볼릭 링크가 있어요: {name!r}")
    if name != _MANIFEST and not _is_backup_target(rel):
        raise BackupError(f"백업 안에 복원할 수 없는 파일이 있어요: {name!r}")
    return name


def _read_zip(plain: bytes) -> tuple[dict, dict[str, bytes]]:
    """(manifest, {이름: 내용}) — 검증·해시 확인까지 끝낸 상태로 돌려준다."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(plain))
    except zipfile.BadZipFile as e:
        raise BackupError("백업 파일이 손상됐어요 (zip 을 열 수 없음).") from e
    infos = zf.infolist()
    if len(infos) > _MAX_ENTRIES:
        raise BackupError("백업 안 파일이 너무 많아요.")
    if sum(i.file_size for i in infos) > _MAX_TOTAL_BYTES:
        raise BackupError("백업 압축 해제 크기가 너무 커요.")
    contents: dict[str, bytes] = {}
    for info in infos:
        name = _validate_entry(info)
        if name in contents:
            raise BackupError(f"백업 안에 같은 파일이 두 번 들어 있어요: {name!r}")
        try:
            contents[name] = zf.read(info)
        except (zipfile.BadZipFile, RuntimeError, OSError) as e:
            raise BackupError(f"백업 안 파일을 읽지 못했어요: {name!r}") from e

    manifest: dict = {}
    raw = contents.pop(_MANIFEST, None)
    if raw is not None:
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            manifest = {}
    if isinstance(manifest, dict):
        for entry in manifest.get("files") or []:
            if not isinstance(entry, dict):
                continue
            name, digest = entry.get("name"), entry.get("sha256")
            if name in contents and digest:
                if hashlib.sha256(contents[name]).hexdigest() != digest:
                    raise BackupError(f"백업 안 파일이 손상됐어요 (해시 불일치): {name!r}")
    else:
        manifest = {}
    if not contents:
        raise BackupError("백업 안에 복원할 파일이 없어요.")
    return manifest, contents


# ---- 공개 API --------------------------------------------------------------------


def export_backup(password: str, out_name: str = "") -> dict:
    """DATA_DIR 상태 파일을 암호화 백업으로 만들어 backups/ 에 저장한다."""
    pw = _check_password(password)
    name = _validate_out_name(out_name)
    files = _collect()
    if not files:
        raise BackupError(f"백업할 파일이 없어요 ({_data_dir()} 안에 상태 파일이 없음).")
    plain, infos = _make_zip(files)
    blob = _encrypt(plain, pw)

    d = _backups_dir(create=True)
    dest = _unique_path(d, name)
    fd, tmp_name = tempfile.mkstemp(dir=d, prefix=".backup-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, dest)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    log.info("백업 생성: %s (파일 %d개)", dest, len(infos))
    return {
        "ok": True,
        "name": dest.name,
        "path": str(dest),
        "size": len(blob),
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "files": infos,
        "message": f"백업을 만들었어요: {dest.name} (파일 {len(infos)}개, {len(blob):,}바이트). "
                   "비밀번호를 잊으면 복원할 수 없어요.",
    }


def list_backups() -> list[dict]:
    """backups/ 안의 *.zip.enc 목록 (최신순). 폴더가 없으면 빈 목록."""
    d = _backups_dir()
    if not d.is_dir():
        return []
    out = []
    for p in d.iterdir():
        if p.is_symlink() or not p.is_file() or not p.name.endswith(".zip.enc"):
            continue
        st = p.stat()
        out.append(
            {
                "name": p.name,
                "path": str(p),
                "size": st.st_size,
                "modified_at": dt.datetime.fromtimestamp(st.st_mtime).astimezone()
                .isoformat(timespec="seconds"),
                "_mtime": st.st_mtime,
            }
        )
    out.sort(key=lambda r: r["_mtime"], reverse=True)
    for r in out:
        del r["_mtime"]
    return out


def _resolve_backup_path(path_or_name: str) -> Path:
    """이름 또는 backups/ 안 경로만 허용한다 (밖의 파일은 읽지 않음)."""
    raw = (path_or_name or "").strip() if isinstance(path_or_name, str) else ""
    if not raw:
        raise BackupError("복원할 백업 이름이 필요해요. list_backups 로 목록을 먼저 보세요.")
    d = _backups_dir()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = d / candidate
    try:
        resolved = candidate.resolve()
        base = d.resolve()
    except OSError as e:
        raise BackupError(f"백업 경로를 확인할 수 없어요: {raw!r}") from e
    if resolved.parent != base:
        raise BackupError("백업 파일은 DATA_DIR/backups/ 안에 있는 것만 복원할 수 있어요.")
    if candidate.is_symlink() or not resolved.is_file():
        raise BackupError(f"그 백업이 없어요: {candidate.name}")
    return resolved


def _snapshot_current() -> Path:
    """복원 전 현재 상태 파일을 backups/pre-restore-<시각>/ 로 복사한다."""
    d = _backups_dir(create=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = d / f"pre-restore-{stamp}"
    n = 2
    while dest.exists():
        dest = d / f"pre-restore-{stamp}-{n}"
        n += 1
    dest.mkdir(parents=True)
    for path, arcname in _collect():
        target = dest / arcname
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_read_file_for_backup(path))
        os.chmod(target, 0o600)
    return dest


def _atomic_write(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".restore-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, dest)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def _restore(contents: dict[str, bytes]) -> None:
    base = _data_dir()
    base.mkdir(parents=True, exist_ok=True)
    # 열린 DB 연결이 교체될 파일(옛 inode)을 계속 잡고 있으면 복원 뒤 쓰기가 사라진다.
    # 연결을 닫아 다음 사용 때 복원된 파일을 새로 열게 한다.
    try:
        from . import db

        db.reset_for_tests()
    except Exception:  # noqa: BLE001 - 연결 정리가 실패해도 복원은 계속
        log.warning("복원 전 DB 연결 닫기 실패", exc_info=True)
    for name, data in contents.items():
        dest = base / name
        if dest.is_symlink():
            dest.unlink()
        _atomic_write(dest, data)
        if dest.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
            # 옛 DB 의 WAL/SHM 이 남아 있으면 복원된 DB 와 섞인다.
            for suffix in ("-wal", "-shm", "-journal"):
                Path(str(dest) + suffix).unlink(missing_ok=True)
    try:
        from . import db

        db.reset_for_tests()
    except Exception:  # noqa: BLE001
        pass


def _rollback(snapshot: Path, restored_names: list[str]) -> None:
    """복원 실패 시 pre-restore 복사본으로 되돌린다 (최선 노력)."""
    base = _data_dir()
    for name in restored_names:
        kept = snapshot / name
        dest = base / name
        try:
            if kept.is_file():
                _atomic_write(dest, kept.read_bytes())
            else:
                dest.unlink(missing_ok=True)
        except OSError:
            log.warning("복원 되돌리기 실패: %s", dest, exc_info=True)


def import_backup(path_or_name: str, password: str, confirmed: bool = False) -> dict:
    """백업 미리보기(confirmed=False) 또는 실제 복원(confirmed=True).

    미리보기는 복호화·검증만 하고 아무것도 바꾸지 않는다.
    복원은 현재 데이터를 backups/pre-restore-<시각>/ 에 먼저 복사한 뒤 진행한다.
    """
    pw = _check_password(password)
    path = _resolve_backup_path(path_or_name)
    manifest, contents = _read_zip(_decrypt(path.read_bytes(), pw))
    files = [
        {"name": name, "size": len(data)} for name, data in sorted(contents.items())
    ]
    result: dict[str, Any] = {
        "ok": True,
        "name": path.name,
        "path": str(path),
        "created_at": manifest.get("created_at", ""),
        "files": files,
        "total_size": sum(f["size"] for f in files),
        "preview": not confirmed,
        "restored": False,
    }
    if not confirmed:
        result["message"] = (
            f"미리보기: {path.name} 안에 파일 {len(files)}개가 있어요. "
            "아직 아무것도 바꾸지 않았어요. 복원하려면 confirmed=True 로 다시 부르세요."
        )
        return result

    snapshot = _snapshot_current()
    result["pre_restore_dir"] = str(snapshot)
    try:
        _restore(contents)
    except Exception as e:  # noqa: BLE001
        _rollback(snapshot, list(contents))
        raise BackupError(
            f"복원하다가 실패해서 이전 상태로 되돌렸어요: {e} (복사본: {snapshot})"
        ) from e
    result["restored"] = True
    result["message"] = (
        f"복원했어요: 파일 {len(files)}개. 복원 전 데이터는 {snapshot.name}/ 에 복사해 뒀어요. "
        "설정·사용자 캐시가 남아 있을 수 있으니 서버 재시작을 권해요."
    )
    log.info("백업 복원: %s (파일 %d개, pre-restore=%s)", path.name, len(files), snapshot)
    return result

