"""NAS 파일 찾기/읽기/저장. 컨테이너에 연결(마운트)한 폴더 안에서만 동작한다."""

from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path

from .config import settings

SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", ".snapshot", "@tmp", "@sharebin", ".git", "node_modules"}
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".log", ".yml", ".yaml", ".xml", ".html", ".srt", ".ini", ".conf"}
MAX_SCAN = 300_000


class NasError(RuntimeError):
    pass


def root() -> Path:
    r = Path(settings.nas_root)
    if not r.is_dir():
        raise NasError(
            f"NAS 폴더가 연결돼 있지 않아요 ({r}). docker-compose.yml 의 volumes 에 공유 폴더를 연결하세요."
        )
    return r.resolve()


def safe_path(rel: str, base: Path | None = None) -> Path:
    base = base or root()
    rel = (rel or "").strip()
    # "/nas/..." 처럼 절대경로로 줘도 루트 안이면 허용
    if rel.startswith(str(base)):
        rel = rel[len(str(base)):]
    p = (base / rel.lstrip("/")).resolve()
    if p != base and base not in p.parents:
        raise NasError("연결된 NAS 폴더 밖은 볼 수 없어요.")
    return p


def _human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.1f}PB"


def _rel(p: Path) -> str:
    return "/" + str(p.relative_to(root()))


def search(keyword: str, folder: str = "", ext: str = "", limit: int = 50, modified_days: int = 0) -> dict:
    base = safe_path(folder)
    terms = [t.lower() for t in re.split(r"\s+", keyword.strip()) if t]
    exts = {("." + e.lower().lstrip(".")) for e in re.split(r"[,\s]+", ext) if e}
    since = 0.0
    if modified_days > 0:
        since = dt.datetime.now().timestamp() - modified_days * 86400
    results, scanned = [], 0
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith("@")]
        for name in dirnames + filenames:
            scanned += 1
            low = name.lower()
            if terms and not all(t in low for t in terms):
                continue
            p = Path(dirpath) / name
            is_dir = name in dirnames
            if exts and (is_dir or p.suffix.lower() not in exts):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if since and st.st_mtime < since:
                continue
            results.append(
                {
                    "path": _rel(p),
                    "dir": is_dir,
                    "size": 0 if is_dir else st.st_size,
                    "mtime": st.st_mtime,
                }
            )
            if len(results) >= limit:
                return {"results": results, "scanned": scanned, "truncated": True}
        if scanned > MAX_SCAN:
            return {"results": results, "scanned": scanned, "truncated": True}
    return {"results": results, "scanned": scanned, "truncated": False}


def list_dir(folder: str = "") -> list[dict]:
    p = safe_path(folder)
    if not p.is_dir():
        raise NasError("폴더가 아니에요.")
    out = []
    for c in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
        if c.name in SKIP_DIRS or c.name.startswith("@"):
            continue
        try:
            st = c.stat()
        except OSError:
            continue
        out.append({"path": _rel(c), "dir": c.is_dir(), "size": 0 if c.is_dir() else st.st_size, "mtime": st.st_mtime})
    return out[:500]


def read_text(path: str, max_chars: int = 20000) -> str:
    p = safe_path(path)
    if not p.is_file():
        raise NasError("파일이 없어요.")
    if p.suffix.lower() not in TEXT_EXT:
        raise NasError(f"텍스트 파일만 읽을 수 있어요 ({', '.join(sorted(TEXT_EXT))}).")
    data = p.read_bytes()[: max_chars * 4]
    for enc in ("utf-8", "cp949"):
        try:
            return data.decode(enc)[:max_chars]
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")[:max_chars]


_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def save(filename: str, content: str, subfolder: str = "") -> str:
    base = Path(settings.nas_save_dir)
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise NasError(f"저장 폴더를 만들 수 없어요 ({base}): {e}") from e
    base = base.resolve()
    target_dir = safe_path(subfolder, base) if subfolder else base
    target_dir.mkdir(parents=True, exist_ok=True)
    name = _BAD.sub("_", filename.strip()) or "메모"
    if not Path(name).suffix:
        name += ".md"
    target = target_dir / name
    stem, suf, n = target.stem, target.suffix, 1
    while target.exists():
        n += 1
        target = target_dir / f"{stem} ({n}){suf}"
    target.write_text(content, encoding="utf-8")
    try:
        return "/" + str(target.relative_to(root()))
    except (ValueError, NasError):
        return str(target)


def fmt(items: list[dict]) -> str:
    lines = []
    for i in items:
        t = dt.datetime.fromtimestamp(i["mtime"]).strftime("%Y-%m-%d")
        if i["dir"]:
            lines.append(f"📁 {i['path']}/  ({t})")
        else:
            lines.append(f"📄 {i['path']}  {_human(i['size'])} ({t})")
    return "\n".join(lines)
