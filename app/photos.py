"""NAS 사진 정리: 날짜별 폴더 정리, 날짜형 이름 바꾸기, 중복·유사 사진 찾기.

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
import threading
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
# 유사 사진 탐지는 사진을 하나하나 열어봐야 해서 상한을 더 낮게 잡는다.
MAX_SIMILAR_FILES = 20_000
SIMILAR_THRESHOLD = 6  # dhash 해밍 거리 기본 임계값 (64비트 중 6비트 이하 차이)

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

_heif_registered = False


def _register_heif() -> bool:
    """pillow-heif opener를 한 번만 등록한다. 패키지가 없으면 False."""
    global _heif_registered
    if _heif_registered:
        return True
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        return False
    _heif_registered = True
    return True


def _exif_date(p: Path) -> dt.datetime | None:
    if p.suffix.lower() not in PHOTO_EXT:
        return None
    try:
        from PIL import Image

        if p.suffix.lower() in (".heic", ".heif") and not _register_heif():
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


# ---- 유사 사진 (perceptual hash) ----------------------------------------------
#
# dhash: 사진을 그레이스케일 9x8로 줄인 뒤 가로 인접 픽셀의 밝기 비교를 64비트로
# 만든다. 크기·압축·밝기가 조금 달라도 같은 사진이면 해시가 거의 같아진다.
# 단, 색상·절대 밝기는 보지 않으므로 단색에 가까운 사진끼리는 오탐이 있을 수 있다.
# 그래서 유사 묶음도 삭제가 아니라 이동 계획으로만 제안하고, 승인은 사용자가 한다.

# (경로, 크기, 수정시각) -> (해시, (가로, 세로)) 또는 None(열기 실패)
_dhash_cache: dict[tuple[str, int, int], tuple[int, tuple[int, int]] | None] = {}
_dhash_cache_lock = threading.Lock()


def _dhash_info(p: Path) -> tuple[int, tuple[int, int]] | None:
    """dhash(64비트)와 EXIF 회전 반영 후 해상도를 구한다. 열 수 없으면 None."""
    if p.suffix.lower() not in PHOTO_EXT:
        return None
    try:
        st = p.stat()
    except OSError:
        return None
    key = (str(p), st.st_size, st.st_mtime_ns)
    with _dhash_cache_lock:
        if key in _dhash_cache:
            return _dhash_cache[key]
    result: tuple[int, tuple[int, int]] | None = None
    try:
        if p.suffix.lower() in (".heic", ".heif") and not _register_heif():
            raise PhotoError("pillow-heif 없음")
        from PIL import Image, ImageOps

        with Image.open(p) as im:
            oriented = ImageOps.exif_transpose(im)
            try:
                small = oriented.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
                px = small.tobytes()  # 모드 "L"이라 픽셀당 1바이트
                dims = oriented.size
            finally:
                if oriented is not im:
                    oriented.close()
        bits = 0
        for row in range(8):
            base = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if px[base + col] > px[base + col + 1] else 0)
        result = (bits, dims)
    except Exception:  # noqa: BLE001 - 깨진 파일·미지원 RAW 등은 유사 탐지에서만 제외
        result = None
    with _dhash_cache_lock:
        if len(_dhash_cache) >= MAX_SIMILAR_FILES:
            _dhash_cache.clear()
        _dhash_cache[key] = result
    return result


def perceptual_hash(p: Path) -> int | None:
    """사진의 dhash(64비트). EXIF 회전을 반영하고, 열기 실패 시 None."""
    info = _dhash_info(p)
    return info[0] if info else None


def hamming_distance(a: int, b: int) -> int:
    """두 해시가 몇 비트 다른지."""
    return (a ^ b).bit_count()


def _similar_groups(
    reps: list[Path], threshold: int
) -> tuple[list[list[Path]], dict[Path, tuple[int, tuple[int, int]]]]:
    """대표 파일들 중 해밍 거리가 threshold 이하인 것끼리 묶는다.

    전수 비교(O(n^2)) 대신 밴딩을 쓴다: 64비트를 threshold+1개 구간으로 나누면
    거리 threshold 이하인 두 해시는 최소 한 구간이 완전히 같으므로(비둘기집 원리),
    구간이 같은 후보 쌍만 비교하면 된다.
    """
    info: dict[Path, tuple[int, tuple[int, int]]] = {}
    for p in reps:
        got = _dhash_info(p)
        if got is not None:
            info[p] = got
    paths = [p for p in reps if p in info]
    parent = list(range(len(paths)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    by_hash: dict[int, list[int]] = defaultdict(list)
    for i, p in enumerate(paths):
        by_hash[info[p][0]].append(i)
    for idxs in by_hash.values():
        for i in idxs[1:]:
            union(idxs[0], i)

    unique = list(by_hash)  # 서로 다른 해시값들만 후보 비교
    bands = threshold + 1
    bounds = [(64 * b) // bands for b in range(bands + 1)]
    buckets: dict[tuple[int, int], list[int]] = defaultdict(list)
    for ui, h in enumerate(unique):
        for b in range(bands):
            lo, width = bounds[b], bounds[b + 1] - bounds[b]
            buckets[(b, (h >> lo) & ((1 << width) - 1))].append(ui)
    seen: set[tuple[int, int]] = set()
    for bucket in buckets.values():
        for x in range(len(bucket)):
            for y in range(x + 1, len(bucket)):
                pair = (bucket[x], bucket[y])
                if pair in seen:
                    continue
                seen.add(pair)
                if hamming_distance(unique[pair[0]], unique[pair[1]]) <= threshold:
                    union(by_hash[unique[pair[0]]][0], by_hash[unique[pair[1]]][0])

    grouped: dict[int, list[Path]] = defaultdict(list)
    for i, p in enumerate(paths):
        grouped[find(i)].append(p)
    return [g for g in grouped.values() if len(g) > 1], info


def _copy_name_penalty(p: Path) -> bool:
    return bool(re.search(r"\(\d+\)|copy|복사본|_\d$", p.stem, re.I))


def plan_duplicates(
    folder: str = "",
    creator: str | None = None,
    *,
    similar: bool = False,
    similar_threshold: int = SIMILAR_THRESHOLD,
) -> dict:
    """중복 파일을 찾아 하나만 남기고 나머지를 _중복확인 폴더로 옮기는 계획을 만든다.

    기본은 내용이 완전히 같은 파일만 찾는다. similar=True 면 dhash 해밍 거리가
    similar_threshold 이하인 유사 사진(리사이즈·재압축본 등)도 묶어서 제안한다.
    유사 묶음에서는 해상도가 가장 높고(같으면 파일이 큰) 것을 남긴다.
    어느 경우든 지우지 않고 이동 계획만 만들며, 실행/되돌리기는 기존과 같다.
    """
    if similar and (
        isinstance(similar_threshold, bool)
        or not isinstance(similar_threshold, int)
        or not 0 <= similar_threshold <= 16
    ):
        raise PhotoError("similar_threshold 는 0~16 사이 정수여야 해요.")
    files = scan(folder, True)
    if similar and sum(1 for p in files if p.suffix.lower() in PHOTO_EXT) > MAX_SIMILAR_FILES:
        raise PhotoError(
            f"유사 사진 탐지는 사진 {MAX_SIMILAR_FILES:,}개까지만 할 수 있어요. 하위 폴더를 지정해 주세요."
        )
    by_size: dict[int, list[Path]] = defaultdict(list)
    for p in files:
        try:
            by_size[p.stat().st_size].append(p)
        except OSError:
            continue
    exact_groups: list[list[Path]] = []
    for size, ps in by_size.items():
        if len(ps) < 2 or size == 0:
            continue
        by_hash: dict[str, list[Path]] = defaultdict(list)
        for p in ps:
            try:
                by_hash[_hash(p)].append(p)
            except OSError:
                continue
        exact_groups += [g for g in by_hash.values() if len(g) > 1]
    for g in exact_groups:
        # 남길 파일: 경로가 가장 짧고(정리된 곳일 가능성) 이름에 (1), copy 등이 없는 것
        g.sort(key=lambda p: (_copy_name_penalty(p), len(str(p)), str(p)))

    similar_groups: list[list[Path]] = []
    hash_info: dict[Path, tuple[int, tuple[int, int]]] = {}
    final_keep: dict[Path, Path] = {}  # 대표 파일 -> 최종적으로 남길 파일
    if similar:
        # 완전일치 사본은 이미 이동 대상이므로, 유사 탐지는 대표(남길 파일+단독 파일)끼리만 한다.
        exact_members = {p for g in exact_groups for p in g}
        reps = [g[0] for g in exact_groups] + [p for p in files if p not in exact_members]
        similar_groups, hash_info = _similar_groups(reps, similar_threshold)
        for g in similar_groups:
            def keep_key(p: Path) -> tuple:
                w, h = hash_info[p][1]
                try:
                    size = p.stat().st_size
                except OSError:
                    size = 0
                return (-(w * h), -size, _copy_name_penalty(p), len(str(p)), str(p))

            g.sort(key=keep_key)
            for p in g:
                final_keep[p] = g[0]

    base = root()
    moves, taken, wasted = [], set(), 0

    def add_move(p: Path, keep: Path, match: str, distance: int | None = None) -> None:
        nonlocal wasted
        dest = _unique((base / DUP_DIR / p.relative_to(base)).resolve(), taken)
        move = {"src": rel(p), "dst": rel(dest), "keep": rel(keep), "match": match}
        if distance is not None:
            move["distance"] = distance
        moves.append(move)
        try:
            wasted += p.stat().st_size
        except OSError:
            pass

    for g in exact_groups:
        # 대표가 유사 묶음에서 밀려났으면, 그 사본들의 '남김'도 최종 남길 파일로 가리킨다.
        keep = final_keep.get(g[0], g[0])
        for p in g[1:]:
            add_move(p, keep, "exact")
    for g in similar_groups:
        keep = g[0]
        for p in g[1:]:
            add_move(p, keep, "similar", hamming_distance(hash_info[p][0], hash_info[keep][0]))

    info = {
        "scanned": len(files),
        "groups": len(exact_groups) + len(similar_groups),
        "exact_groups": len(exact_groups),
        "similar_groups": len(similar_groups),
        "wasted_bytes": wasted,
        "folder": folder or "/",
    }
    if similar:
        info["similar_threshold"] = similar_threshold
        info["hashed"] = len(hash_info)
    return _store("duplicates", moves, info, creator=creator)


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
        exact_n = info.get("exact_groups", info["groups"])
        similar_n = info.get("similar_groups", 0)
        similar_part = f", 비슷한 사진 묶음 {similar_n}개" if similar_n else ""
        head = (
            f"중복 찾기 계획 #{plan['id']} (아직 아무것도 안 바뀜)\n"
            f"- {info['scanned']:,}개 확인 → 똑같은 파일 묶음 {exact_n}개{similar_part}, 옮길 사본 {len(moves)}개 "
            f"(공간 {_human(info['wasted_bytes'])})\n"
            f"- 사본은 지우지 않고 /{DUP_DIR} 폴더로 옮깁니다. 확인 후 File Station에서 직접 지우세요."
        )
        if similar_n:
            head += (
                "\n- [유사] 묶음은 크기·압축만 다른 같은 사진일 수 있지만 다른 사진이 섞일 수도 있어요. "
                "승인 전에 꼭 눈으로 확인하세요. 남길 파일은 해상도가 가장 높은 쪽입니다."
            )
        lines = []
        for m in moves[:sample]:
            if m.get("match") == "similar":
                dist = f", 해시 거리 {m['distance']}" if "distance" in m else ""
                lines.append(f"  [유사] {m['src']}  (남김: {m['keep']}{dist})")
            else:
                lines.append(f"  [완전일치] {m['src']}  (남김: {m['keep']})")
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
