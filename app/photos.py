"""NAS 사진 정리: 날짜별 폴더 정리, 날짜형 이름 바꾸기, 중복 찾기.

안전 원칙
- 항상 '계획(미리보기)'을 먼저 만들고, 사용자가 승인한 계획 번호로만 실행한다.
- 파일을 지우지 않는다. 중복은 '_중복확인' 폴더로 옮길 뿐이고, 삭제는 사용자가 File Station에서 직접 한다.
- 실행할 때마다 되돌리기 기록을 남겨 photo_undo 로 원래 자리로 되돌릴 수 있다.
- 계획 ID는 추측하기 어렵게 길게 만들고, 실행/되돌리기는 계획을 만든 사람 본인이나
  주인만 할 수 있다 (생성자가 기록되지 않은 옛 계획은 주인만).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import secrets
import shutil
import time
from collections import defaultdict
from pathlib import Path

from . import statefile, users
from .config import settings

PHOTO_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".dng", ".cr2", ".cr3", ".nef", ".arw", ".raf", ".orf", ".rw2"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".mts"}
MEDIA_EXT = PHOTO_EXT | VIDEO_EXT
SKIP_DIRS = {"@eaDir", "#recycle", "#snapshot", "@tmp", "@sharebin", ".git"}
DUP_DIR = "_중복확인"
MAX_FILES = 200_000

_NAME_DATE = [
    re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])[ _T-]?([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d)"),
    re.compile(r"(?<!\d)(20\d{2}|19\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)"),
]


class PhotoError(RuntimeError):
    pass


def root() -> Path:
    r = Path(settings.photo_root)
    if not r.is_dir():
        raise PhotoError(
            f"사진 폴더가 연결돼 있지 않아요 ({r}). docker-compose.yml 에서 사진 공유 폴더를 /photos 로 연결하세요."
        )
    return r.resolve()


def safe(rel: str) -> Path:
    base = root()
    rel = (rel or "").strip()
    if rel.startswith(str(base)):
        rel = rel[len(str(base)):]
    p = (base / rel.lstrip("/")).resolve()
    if p != base and base not in p.parents:
        raise PhotoError("사진 폴더 밖은 건드릴 수 없어요.")
    return p


def rel(p: Path) -> str:
    return "/" + str(p.relative_to(root()))


def _plans_dir() -> Path:
    d = Path(settings.data_dir) / "photo_plans"
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---- 날짜 알아내기 -------------------------------------------------------------

def _exif_date(p: Path) -> dt.datetime | None:
    if p.suffix.lower() not in PHOTO_EXT:
        return None
    try:
        from PIL import Image

        if p.suffix.lower() in (".heic", ".heif"):
            try:
                import pillow_heif

                pillow_heif.register_heif_opener()
            except ImportError:
                return None
        with Image.open(p) as im:
            ex = im.getexif()
            raw = ex.get_ifd(0x8769).get(36867) or ex.get_ifd(0x8769).get(36868) or ex.get(306)
        if raw:
            return dt.datetime.strptime(str(raw).strip()[:19], "%Y:%m:%d %H:%M:%S")
    except Exception:  # noqa: BLE001
        return None
    return None


def _name_date(name: str) -> dt.datetime | None:
    for rx in _NAME_DATE:
        m = rx.search(name)
        if m:
            try:
                g = [int(x) for x in m.groups()]
                return dt.datetime(*g)
            except ValueError:
                continue
    return None


def taken_at(p: Path) -> tuple[dt.datetime, str]:
    d = _exif_date(p)
    if d and 1990 < d.year <= dt.datetime.now().year + 1:
        return d, "exif"
    d = _name_date(p.name)
    if d and 1990 < d.year <= dt.datetime.now().year + 1:
        return d, "filename"
    return dt.datetime.fromtimestamp(p.stat().st_mtime), "mtime"


# ---- 파일 훑기 ---------------------------------------------------------------

def scan(folder: str = "", recursive: bool = True) -> list[Path]:
    base = safe(folder)
    out: list[Path] = []
    if recursive:
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith("@") and d != DUP_DIR]
            for f in filenames:
                if Path(f).suffix.lower() in MEDIA_EXT:
                    out.append(Path(dirpath) / f)
            if len(out) > MAX_FILES:
                raise PhotoError(f"파일이 너무 많아요 ({MAX_FILES:,}개 초과). 하위 폴더를 지정해 주세요.")
    else:
        out = [c for c in base.iterdir() if c.is_file() and c.suffix.lower() in MEDIA_EXT]
    return sorted(out)


# ---- 계획 만들기 --------------------------------------------------------------

def _unique(dest: Path, taken: set[Path]) -> Path:
    cand, n = dest, 1
    while cand in taken or cand.exists():
        n += 1
        cand = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
    taken.add(cand)
    return cand


def plan_organize(
    folder: str = "",
    dest_folder: str = "",
    folder_format: str = "{year}/{year}-{month}",
    rename: bool = False,
    recursive: bool = True,
    creator: str | None = None,
) -> dict:
    """날짜별 폴더로 옮기는(필요하면 이름도 바꾸는) 계획을 만든다. 파일은 건드리지 않는다."""
    if "{" not in folder_format and not rename:
        raise PhotoError("folder_format 에 {year} 같은 날짜 칸이 있어야 해요.")
    files = scan(folder, recursive)
    dest_base = safe(dest_folder) if dest_folder else safe(folder)
    moves, sources = [], defaultdict(int)
    taken: set[Path] = set()
    for p in files:
        d, src = taken_at(p)
        sources[src] += 1
        sub = folder_format.format(year=f"{d.year:04d}", month=f"{d.month:02d}", day=f"{d.day:02d}") if folder_format else ""
        name = f"{d:%Y%m%d_%H%M%S}{p.suffix.lower()}" if rename else p.name
        dest = (dest_base / sub / name).resolve()
        if dest == p:
            continue
        dest = _unique(dest, taken)
        moves.append({"src": rel(p), "dst": rel(dest), "date_source": src})
    return _store("organize", moves, {"scanned": len(files), "date_sources": dict(sources), "folder": folder or "/"},
                  creator=creator)


def _hash(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def plan_duplicates(folder: str = "", creator: str | None = None) -> dict:
    """내용이 완전히 같은 파일을 찾아, 하나만 남기고 나머지를 _중복확인 폴더로 옮기는 계획을 만든다."""
    files = scan(folder, True)
    by_size: dict[int, list[Path]] = defaultdict(list)
    for p in files:
        try:
            by_size[p.stat().st_size].append(p)
        except OSError:
            continue
    groups = []
    for size, ps in by_size.items():
        if len(ps) < 2 or size == 0:
            continue
        by_hash: dict[str, list[Path]] = defaultdict(list)
        for p in ps:
            try:
                by_hash[_hash(p)].append(p)
            except OSError:
                continue
        groups += [g for g in by_hash.values() if len(g) > 1]
    base = root()
    moves, taken, wasted = [], set(), 0
    for g in groups:
        # 남길 파일: 경로가 가장 짧고(정리된 곳일 가능성) 이름에 (1), copy 등이 없는 것
        g.sort(key=lambda p: (bool(re.search(r"\(\d+\)|copy|복사본|_\d$", p.stem, re.I)), len(str(p)), str(p)))
        keep = g[0]
        for p in g[1:]:
            dest = _unique((base / DUP_DIR / p.relative_to(base)).resolve(), taken)
            moves.append({"src": rel(p), "dst": rel(dest), "keep": rel(keep)})
            wasted += p.stat().st_size
    return _store("duplicates", moves, {"scanned": len(files), "groups": len(groups), "wasted_bytes": wasted, "folder": folder or "/"},
                  creator=creator)


def _actor(actor: str | None) -> str:
    """지금 요청한 사람 이름. 명시하면 그 값, 아니면 현재 사용자(인증 없으면 주인)."""
    if actor:
        return actor
    try:
        return users.me().name
    except PermissionError as e:
        raise PhotoError(str(e)) from e


def _store(kind: str, moves: list[dict], info: dict, creator: str | None = None) -> dict:
    pid = time.strftime("%m%d") + "-" + secrets.token_hex(8)  # 추측 방지: 64비트 무작위
    plan = {"id": pid, "kind": kind, "created": time.time(), "creator": _actor(creator),
            "moves": moves, "info": info, "applied": False}
    _save_plan(plan)
    return plan


def _save_plan(plan: dict) -> None:
    statefile.save_json(_plans_dir() / f"{plan['id']}.json", plan, secret=True, indent=None)


def load_plan(pid: str) -> dict:
    # 새 형식 MMDD-<16 hex>, 옛 형식 MMDD-<4 hex> 모두 허용
    if not re.fullmatch(r"[0-9]{4}-[0-9a-f]{4,16}", pid or ""):
        raise PhotoError("계획 번호 형식이 이상해요.")
    f = _plans_dir() / f"{pid}.json"
    if not f.exists():
        raise PhotoError("그 계획 번호가 없어요.")
    try:
        return statefile.load_json(f, dict, expect=dict, secret=True)
    except statefile.StateCorruptError as e:
        raise PhotoError(str(e)) from e


def _require_owner_or_creator(plan: dict, actor: str | None) -> str:
    """계획 실행/되돌리기는 만든 사람 본인이나 주인만. 생성자 없는 옛 계획은 주인만."""
    who = _actor(actor)
    creator = plan.get("creator") if isinstance(plan.get("creator"), str) else ""
    if who != users.OWNER and who != creator:
        raise PhotoError("이 계획은 만든 사람이나 주인만 실행/되돌리기 할 수 있어요.")
    return who


# ---- 실행 / 되돌리기 ------------------------------------------------------------

def _move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise FileExistsError(str(dst))
    shutil.move(str(src), str(dst))
    # 시놀로지 썸네일 폴더(@eaDir)도 같이 옮겨서 Photos가 다시 만들 필요 없게
    ea_src = src.parent / "@eaDir" / src.name
    if ea_src.is_dir():
        ea_dst = dst.parent / "@eaDir" / dst.name
        if not ea_dst.exists():
            ea_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(ea_src), str(ea_dst))


def apply(pid: str, actor: str | None = None) -> dict:
    plan = load_plan(pid)
    who = _require_owner_or_creator(plan, actor)
    if plan.get("applied"):
        raise PhotoError("이미 실행한 계획이에요.")
    if time.time() - plan["created"] > 24 * 3600:
        raise PhotoError("만든 지 하루가 지난 계획이에요. 다시 계획을 만들어 주세요.")
    done, skipped = [], []
    for m in plan["moves"]:
        src, dst = safe(m["src"]), safe(m["dst"])
        if not src.exists():
            skipped.append({**m, "reason": "원본 없음"})
            continue
        try:
            _move(src, dst)
            done.append(m)
        except Exception as e:  # noqa: BLE001
            skipped.append({**m, "reason": str(e)})
    plan.update(applied=True, applied_at=time.time(), applied_by=who, done=done, skipped=skipped)
    _save_plan(plan)
    _cleanup_empty({safe(m["src"]).parent for m in done})
    return {"id": pid, "moved": len(done), "skipped": skipped}


def undo(pid: str, actor: str | None = None) -> dict:
    plan = load_plan(pid)
    who = _require_owner_or_creator(plan, actor)
    if not plan.get("applied"):
        raise PhotoError("아직 실행하지 않은 계획이에요.")
    if plan.get("undone"):
        raise PhotoError("이미 되돌린 계획이에요.")
    back, failed = 0, []
    for m in reversed(plan.get("done", [])):
        src, dst = safe(m["dst"]), safe(m["src"])
        try:
            _move(src, dst)
            back += 1
        except Exception as e:  # noqa: BLE001
            failed.append({**m, "reason": str(e)})
    plan["undone"] = True
    plan["undone_by"] = who
    _save_plan(plan)
    _cleanup_empty({safe(m["dst"]).parent for m in plan.get("done", [])})
    return {"id": pid, "restored": back, "failed": failed}


def _cleanup_empty(dirs: set[Path]) -> None:
    base = root()
    for d in sorted(dirs, key=lambda x: len(str(x)), reverse=True):
        cur = d
        while cur != base and base in cur.parents:
            try:
                ea = cur / "@eaDir"
                if ea.is_dir() and not any(ea.iterdir()):
                    ea.rmdir()
                cur.rmdir()  # 비어 있을 때만 성공
            except OSError:
                break
            cur = cur.parent


def _human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024
    return f"{n:.1f}TB"


def fmt_plan(plan: dict, sample: int = 25) -> str:
    info, moves = plan["info"], plan["moves"]
    if plan["kind"] == "duplicates":
        head = (
            f"중복 찾기 계획 #{plan['id']} (아직 아무것도 안 바뀜)\n"
            f"- {info['scanned']:,}개 확인 → 똑같은 파일 묶음 {info['groups']}개, 옮길 사본 {len(moves)}개 "
            f"(공간 {_human(info['wasted_bytes'])})\n"
            f"- 사본은 지우지 않고 /{DUP_DIR} 폴더로 옮깁니다. 확인 후 File Station에서 직접 지우세요."
        )
        lines = [f"  {m['src']}  (남김: {m['keep']})" for m in moves[:sample]]
    else:
        ds = info.get("date_sources", {})
        head = (
            f"사진 정리 계획 #{plan['id']} (아직 아무것도 안 바뀜)\n"
            f"- {info['scanned']:,}개 확인 → {len(moves):,}개 이동/이름변경\n"
            f"- 날짜 근거: 촬영정보(EXIF) {ds.get('exif', 0):,} · 파일이름 {ds.get('filename', 0):,} · "
            f"수정시각 {ds.get('mtime', 0):,} (수정시각 기준은 실제 촬영일과 다를 수 있어요)"
        )
        lines = [f"  {m['src']}  →  {m['dst']}" for m in moves[:sample]]
    more = f"\n  … 외 {len(moves) - sample:,}개" if len(moves) > sample else ""
    tail = (
        f"\n\n사용자에게 이 계획을 보여주고 승인받으면 photo_apply(plan_id='{plan['id']}') 로 실행하세요. "
        "실행 후에도 photo_undo 로 되돌릴 수 있어요."
    ) if moves else "\n\n바꿀 것이 없어요."
    return head + ("\n\n예시:\n" + "\n".join(lines) + more if lines else "") + tail
