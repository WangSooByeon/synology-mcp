"""옵시디언 보관함(NAS의 MCP/옵시디언 폴더) 노트 찾기·읽기·쓰기.

원본은 NAS에 있고, 노트북 옵시디언과 피클(구글 드라이브 동기화)은 보는 창이다.
지우기는 없다. 통째로 바꿀 때는 이전 내용을 보관함의 .trash 폴더(옵시디언 휴지통)에 남긴다.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from pathlib import Path

from .config import settings
from .nasfiles import NasError, safe_path

SKIP = {".obsidian", ".trash", "@eaDir", "#recycle", ".git"}
_BAD = re.compile(r'[\\:*?"<>|\x00-\x1f]')
MAX_NOTE = 200_000


def vault() -> Path:
    d = os.environ.get("OBSIDIAN_DIR") or str(Path(settings.nas_save_dir) / "옵시디언")
    p = Path(d)
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise NasError(f"옵시디언 폴더를 만들 수 없어요 ({p}): {e}") from e
    return p.resolve()


def _notes(base: Path):
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP and not d.startswith("@")]
        for f in filenames:
            if f.lower().endswith(".md"):
                yield Path(dirpath) / f


def _rel(p: Path, base: Path) -> str:
    return str(p.relative_to(base))


def _clean(name: str) -> str:
    name = (name or "").strip().strip("[]").strip()
    if not name:
        raise NasError("노트 이름을 알려 주세요.")
    name = _BAD.sub("_", name)
    if not name.lower().endswith(".md"):
        name += ".md"
    return name


def find(note: str) -> Path | None:
    """'진행 기록', '[[진행 기록]]', '폴더/진행 기록.md' 모두 받는다."""
    base = vault()
    name = _clean(note)
    p = safe_path(name, base)
    if p.is_file():
        return p
    want = Path(name).name.lower()
    for q in _notes(base):
        if q.name.lower() == want:
            return q
    return None


def list_notes(folder: str = "", limit: int = 100) -> list[dict]:
    base = vault()
    start = safe_path(folder, base) if folder else base
    items = []
    for p in _notes(start):
        st = p.stat()
        items.append({"note": _rel(p, base)[:-3], "size": st.st_size, "mtime": st.st_mtime})
    items.sort(key=lambda i: -i["mtime"])
    return items[:limit]


def search(query: str, limit: int = 20) -> list[dict]:
    base = vault()
    terms = [t.lower() for t in query.split() if t]
    if not terms:
        raise NasError("찾을 단어를 알려 주세요.")
    hits = []
    for p in _notes(base):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")[:MAX_NOTE]
        except OSError:
            continue
        low = text.lower()
        name = p.stem.lower()
        if not all(t in low or t in name for t in terms):
            continue
        score = sum(low.count(t) for t in terms) + sum(5 for t in terms if t in name)
        lines = [ln.strip() for ln in text.splitlines() if any(t in ln.lower() for t in terms)]
        hits.append({"note": _rel(p, base)[:-3], "score": score, "lines": lines[:3], "mtime": p.stat().st_mtime})
    hits.sort(key=lambda h: (-h["score"], -h["mtime"]))
    return hits[:limit]


def read(note: str, max_chars: int = 20000) -> str:
    p = find(note)
    if not p:
        raise NasError(f"'{note}' 노트가 없어요. obsidian_list 로 이름을 확인해 주세요.")
    return p.read_text(encoding="utf-8", errors="replace")[:max_chars]


def write(note: str, content: str, mode: str = "append", folder: str = "") -> str:
    """mode: append(끝에 덧붙이기, 없으면 새로), new(새 노트, 이미 있으면 거절), replace(통째로 바꾸기, 이전 것은 .trash)."""
    if mode not in ("append", "new", "replace"):
        raise NasError("mode 는 append, new, replace 중 하나예요.")
    if len(content) > MAX_NOTE:
        raise NasError("내용이 너무 길어요 (20만 자까지).")
    base = vault()
    existing = find(note) if not folder else None
    if existing is None:
        target = safe_path(str(Path(folder or "") / _clean(note)), base)
    else:
        target = existing
    target.parent.mkdir(parents=True, exist_ok=True)
    rel = _rel(target, base)[:-3]
    now = dt.datetime.now()

    if mode == "new":
        if target.exists():
            raise NasError(f"'{rel}' 노트가 이미 있어요. 덧붙이려면 append, 바꾸려면 replace 로 해 주세요.")
        target.write_text(content.rstrip() + "\n", encoding="utf-8")
        return f"새 노트를 만들었어요: [[{rel}]]"

    if mode == "append":
        if not target.exists():
            target.write_text(content.rstrip() + "\n", encoding="utf-8")
            return f"노트가 없어서 새로 만들었어요: [[{rel}]]"
        old = target.read_text(encoding="utf-8", errors="replace")
        sep = "" if old.endswith("\n") else "\n"
        target.write_text(old + sep + "\n" + content.rstrip() + "\n", encoding="utf-8")
        return f"[[{rel}]] 끝에 덧붙였어요."

    # replace
    if target.exists():
        trash = base / ".trash"
        trash.mkdir(exist_ok=True)
        backup = trash / f"{target.stem} {now:%Y%m%d-%H%M%S}.md"
        backup.write_bytes(target.read_bytes())
    target.write_text(content.rstrip() + "\n", encoding="utf-8")
    return f"[[{rel}]] 내용을 바꿨어요 (이전 내용은 옵시디언 휴지통 .trash 에 있어요)."


def fmt_list(items: list[dict]) -> str:
    if not items:
        return "(노트가 없어요)"
    return "\n".join(
        f"📝 [[{i['note']}]]  ({dt.datetime.fromtimestamp(i['mtime']):%Y-%m-%d %H:%M})" for i in items
    )


def fmt_search(hits: list[dict]) -> str:
    if not hits:
        return "찾는 내용이 든 노트가 없어요."
    out = []
    for h in hits:
        out.append(f"📝 [[{h['note']}]]")
        out += [f"   · {ln[:160]}" for ln in h["lines"]]
    return "\n".join(out)
