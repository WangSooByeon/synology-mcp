"""사진 의미 검색: 말로 사진 찾기 ("바다에서 찍은 사진").

CLIP 같은 로컬 임베딩 모델은 NAS 자원·이미지 크기 부담이 커서 쓰지 않는다.
대신 사진마다 (1) 메타데이터(파일명·폴더·촬영일·카메라)와 (2) Gemini 비전이 만든
한국어 설명·태그를 FTS5(trigram)로 색인해 부분일치+동의어로 찾는다.

- 색인은 점진적이다: 한 번에 max_photos장까지만 AI 설명을 만들고, 이미 설명이 있는
  사진은 건너뛴다. 중간에 끊겨도 다음 호출에서 이어서 한다(재개 가능).
- AI 설명 비용은 quota photo_vision(기본 하루 200장, 주인 무제한)으로 막는다.
- GEMINI_API_KEY가 없으면 메타데이터만 색인하고 안내한다. 검색은 그래도 동작한다.
- 사진 파일은 건드리지 않는다. 색인은 공용 DB의 photo_semantic 테이블에만 쌓인다.
"""

from __future__ import annotations

import asyncio
import io
import re
import sqlite3
import time
from pathlib import Path

from . import db, gemini, photos, quota

MAX_THUMB_PX = 768
DEFAULT_MAX_PHOTOS = 50
DESCRIBE_PROMPT = (
    "이 사진을 나중에 말로 찾을 수 있게 한국어로 설명해 주세요. "
    "장소 종류(바다/산/도시/실내 등), 보이는 것, 사람 수와 분위기, 계절·시간대, "
    "글자가 있으면 그 내용을 포함해 3~5문장으로 쓰고, 마지막 줄에 쉼표로 구분한 태그 10개를 붙여 주세요. "
    "사람 얼굴이 누구인지는 추측하지 마세요."
)

# 검색어 동의어 확장 (설명에 다른 단어로 적혀 있어도 찾히게)
SYNONYMS: dict[str, list[str]] = {
    "바다": ["해변", "바닷가", "해수욕장", "beach", "파도"],
    "산": ["등산", "정상", "봉우리", "mountain"],
    "강아지": ["개", "반려견", "dog", "멍멍"],
    "고양이": ["냥이", "cat", "반려묘"],
    "아기": ["유아", "신생아", "baby"],
    "음식": ["요리", "식사", "맛집", "food"],
    "노을": ["석양", "일몰", "sunset"],
    "눈": ["설경", "겨울", "snow"],
    "꽃": ["벚꽃", "꽃밭", "flower"],
    "여행": ["관광", "휴가", "trip"],
}


class PhotoSemanticError(RuntimeError):
    pass


def _ensure_schema() -> sqlite3.Connection:
    c = db.conn()
    c.execute(
        "CREATE TABLE IF NOT EXISTS photo_semantic ("
        " path TEXT PRIMARY KEY, mtime REAL NOT NULL, size INTEGER NOT NULL,"
        " taken_at TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',"
        " metadata TEXT NOT NULL DEFAULT '', indexed_at REAL NOT NULL)"
    )
    exists = c.execute("SELECT 1 FROM sqlite_master WHERE name='photo_semantic_fts'").fetchone()
    if not exists:
        tokenize = "trigram" if db.HAS_TRIGRAM else "unicode61"
        try:
            c.execute(
                "CREATE VIRTUAL TABLE photo_semantic_fts USING fts5("
                f"path UNINDEXED, text, tokenize='{tokenize}')"
            )
        except sqlite3.OperationalError:
            c.execute(
                "CREATE VIRTUAL TABLE photo_semantic_fts USING fts5("
                "path UNINDEXED, text, tokenize='unicode61')"
            )
    return c


def _metadata(p: Path) -> tuple[str, str]:
    """(촬영일 문자열, 검색용 메타데이터 텍스트)."""
    taken, _src = photos.taken_at(p)
    taken_s = taken.strftime("%Y-%m-%d")
    parts = [p.name, p.parent.name, taken_s, taken.strftime("%Y년 %m월")]
    try:
        if p.suffix.lower() in (".heic", ".heif"):
            photos._register_heif()
        from PIL import Image

        with Image.open(p) as im:
            ex = im.getexif()
            make = str(ex.get(271) or "").strip()
            model = str(ex.get(272) or "").strip()
            if make or model:
                parts.append(f"{make} {model}".strip())
            parts.append(f"{im.width}x{im.height}")
    except Exception:  # noqa: BLE001 - 메타데이터는 없어도 색인은 계속
        pass
    return taken_s, " ".join(x for x in parts if x)


def _thumb_jpeg(p: Path) -> bytes:
    """AI에 보낼 작은 JPEG. 원본이 크면 줄여서 비용·전송을 아낀다."""
    if p.suffix.lower() in (".heic", ".heif") and not photos._register_heif():
        raise PhotoSemanticError("HEIC를 열 수 없어요 (pillow-heif 없음).")
    from PIL import Image, ImageOps

    with Image.open(p) as im:
        oriented = ImageOps.exif_transpose(im)
        try:
            rgb = oriented.convert("RGB")
            rgb.thumbnail((MAX_THUMB_PX, MAX_THUMB_PX))
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=80)
            return buf.getvalue()
        finally:
            if oriented is not im:
                oriented.close()


def _store(c: sqlite3.Connection, rel: str, mtime: float, size: int,
           taken_at: str, description: str, metadata: str) -> None:
    with db.write_tx() as tx:
        tx.execute("DELETE FROM photo_semantic_fts WHERE path=?", (rel,))
        tx.execute(
            "INSERT INTO photo_semantic_fts(path, text) VALUES (?,?)",
            (rel, (description + " " + metadata).strip()),
        )
        tx.execute(
            "INSERT INTO photo_semantic(path, mtime, size, taken_at, description, metadata, indexed_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, "
            "size=excluded.size, taken_at=excluded.taken_at, description=excluded.description, "
            "metadata=excluded.metadata, indexed_at=excluded.indexed_at",
            (rel, mtime, size, taken_at, description, metadata, time.time()),
        )


async def index_photos(folder: str = "", max_photos: int = DEFAULT_MAX_PHOTOS,
                       describe_fn=None, user: str | None = None) -> dict:
    """folder 아래 사진을 색인한다. AI 설명은 이번 호출에서 max_photos장까지만 새로 만든다.

    반환: {scanned, described, metadata_only, unchanged, skipped, remaining, ai_available}
    - remaining: 아직 AI 설명이 없는 사진 수 (다시 부르면 이어서 색인)
    - describe_fn: 테스트용 주입 (bytes -> 설명 문자열, 동기/비동기)
    """
    max_photos = max(1, int(max_photos))
    files = [p for p in photos.scan(folder, True) if p.suffix.lower() in photos.PHOTO_EXT]
    c = _ensure_schema()
    existing = {
        r["path"]: (r["mtime"], r["size"], r["description"])
        for r in c.execute("SELECT path, mtime, size, description FROM photo_semantic").fetchall()
    }
    ai_available = describe_fn is not None or gemini.configured()
    counts = {"scanned": len(files), "described": 0, "metadata_only": 0,
              "unchanged": 0, "skipped": 0, "remaining": 0, "ai_available": ai_available}
    quota_hit = False
    for p in files:
        rel = photos.rel(p)
        try:
            st = p.stat()
        except OSError:
            counts["skipped"] += 1
            continue
        prev = existing.get(rel)
        same = prev is not None and prev[0] == st.st_mtime and prev[1] == st.st_size
        if same and prev[2]:
            counts["unchanged"] += 1
            continue
        taken_at, metadata = await asyncio.to_thread(_metadata, p)
        description = prev[2] if same else ""
        want_ai = ai_available and not description
        if want_ai and counts["described"] < max_photos and not quota_hit:
            try:
                quota.check_and_count("photo_vision", user=user)
            except quota.QuotaError:
                quota_hit = True
                want_ai = False
            else:
                try:
                    thumb = await asyncio.to_thread(_thumb_jpeg, p)
                    if describe_fn is not None:
                        got = describe_fn(thumb)
                        description = await got if asyncio.iscoroutine(got) else got
                    else:
                        description = (await gemini.describe_image(thumb, prompt=DESCRIBE_PROMPT))["text"]
                    description = (description or "").strip()
                except Exception:  # noqa: BLE001 - 한 장 실패가 전체 색인을 막으면 안 됨
                    description = ""
                    counts["skipped"] += 1
        if description and not (same and prev[2] == description):
            counts["described"] += 1
        elif not description:
            counts["metadata_only"] += 1
            if ai_available:
                counts["remaining"] += 1
        _store(c, rel, st.st_mtime, st.st_size, taken_at, description, metadata)
    counts["quota_hit"] = quota_hit
    return counts


_PARTICLES = ("에서", "으로", "에게", "한테", "이랑", "하고", "의", "을", "를", "이", "가", "은", "는", "에", "로", "와", "과", "도")


def _expand(terms: list[str]) -> list[str]:
    out: list[str] = []
    for t in terms:
        out.append(t)
        out.extend(SYNONYMS.get(t, []))
        out.extend(k for k, vs in SYNONYMS.items() if t in vs)  # 역방향: 해수욕장 -> 바다
        for particle in _PARTICLES:  # "바다에서" -> "바다" + 동의어
            if t.endswith(particle) and len(t) > len(particle) + 1:
                stem = t[: -len(particle)]
                out.append(stem)
                out.extend(SYNONYMS.get(stem, []))
                break
    return list(dict.fromkeys(out))


def search(query: str, limit: int = 20) -> list[dict]:
    """말로 사진 찾기. [{path, taken_at, description, snippet}] 관련도 순."""
    terms = [t for t in re.split(r"\s+", (query or "").strip()) if t]
    if not terms:
        return []
    limit = max(1, min(int(limit), 50))
    c = _ensure_schema()
    expanded = _expand(terms)
    out: list[dict] = []
    seen: set[str] = set()

    def add(path: str, snippet: str) -> None:
        if path in seen or len(out) >= limit:
            return
        row = c.execute(
            "SELECT taken_at, description FROM photo_semantic WHERE path=?", (path,)
        ).fetchone()
        seen.add(path)
        out.append({
            "path": path,
            "taken_at": row["taken_at"] if row else "",
            "description": row["description"] if row else "",
            "snippet": " ".join((snippet or "").split()),
        })

    long_terms = [t.replace('"', "") for t in expanded if len(t) >= 3]
    if long_terms:
        match = " OR ".join(f'"{t}"' for t in long_terms)
        try:
            rows = c.execute(
                "SELECT path, text, snippet(photo_semantic_fts, 1, '[', ']', '…', 24) AS snip, "
                "bm25(photo_semantic_fts) AS score "
                "FROM photo_semantic_fts WHERE photo_semantic_fts MATCH ? "
                "ORDER BY bm25(photo_semantic_fts) LIMIT ?",
                (match, limit * 3),
            ).fetchall()
            # 원래 검색어와 많이 겹치는 사진을 앞으로 (동의어만 맞은 사진보다 우선).
            # 조사가 붙은 단어("바다에서")는 어간("바다") 포함 여부로 센다.
            def matched(text: str) -> int:
                return sum(1 for t in terms if t in text or t[:2] in text)

            for r in sorted(rows, key=lambda r: (-matched(r["text"]), r["score"])):
                add(r["path"], r["snip"])
        except sqlite3.OperationalError:
            pass
    if len(out) < limit:
        cond = " OR ".join(["text LIKE ? ESCAPE '\\'"] * len(expanded))
        params = ["%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                  for t in expanded]
        rows = c.execute(
            f"SELECT path, text FROM photo_semantic_fts WHERE {cond} ORDER BY path LIMIT ?",
            (*params, limit * 3),
        ).fetchall()

        def matched_like(text: str) -> int:
            return sum(1 for t in expanded if t in text)

        for r in sorted(rows, key=lambda r: -matched_like(r["text"])):
            if len(out) >= limit:
                break
            add(r["path"], r["text"][:180])
    return out


def stats() -> dict:
    c = _ensure_schema()
    total = c.execute("SELECT COUNT(*) FROM photo_semantic").fetchone()[0]
    described = c.execute(
        "SELECT COUNT(*) FROM photo_semantic WHERE description != ''"
    ).fetchone()[0]
    return {"total": total, "described": described, "pending": total - described}


def fmt_index(r: dict) -> str:
    lines = [
        f"사진 의미 색인: {r['scanned']:,}장 확인, AI 설명 새로 {r['described']}장, "
        f"메타데이터만 {r['metadata_only']}장, 그대로 {r['unchanged']}장, 건너뜀 {r['skipped']}장"
    ]
    if not r.get("ai_available"):
        lines.append("ℹ️ GEMINI_API_KEY가 없어 파일명·폴더·촬영일만 색인했어요. "
                     "키를 넣고 다시 색인하면 사진 내용으로도 찾을 수 있어요.")
    elif r.get("remaining"):
        lines.append(f"아직 AI 설명이 없는 사진이 {r['remaining']}장 있어요. "
                     "photo_semantic_index를 다시 부르면 이어서 색인해요.")
    if r.get("quota_hit"):
        lines.append("⚠️ 오늘 사진 설명 쿼터(QUOTA_PHOTO_VISION_DAILY)를 다 써서 나머지는 내일 이어서 해요.")
    return "\n".join(lines)


def fmt(results: list[dict]) -> str:
    if not results:
        return "찾은 사진이 없어요. photo_semantic_index로 색인을 먼저 만들거나 갱신해 보세요."
    lines = ["## 사진 의미 검색 결과", ""]
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. **{r['path']}**" + (f" ({r['taken_at']})" if r.get("taken_at") else ""))
        if r.get("snippet"):
            lines.append(f"   > {r['snippet']}")
    return "\n".join(lines)
