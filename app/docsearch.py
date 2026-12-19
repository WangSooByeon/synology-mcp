"""NAS 문서 내용 검색: 공유 폴더의 txt/md/csv/log/json/pdf와 이미지 문서를 SQLite FTS5로 색인한다.

스캔 PDF(글자 없는 페이지의 이미지)와 이미지 파일(jpg/png 등)은 tesseract OCR로 읽는다.
OCR이 없으면(로컬 실행 등) 그 파일만 건너뛰고 사유를 표시한다. Docker 이미지에는
tesseract + 한국어 데이터가 들어 있다. OCR_ENABLED=0 으로 끌 수 있고,
OCR_LANG(기본 kor+eng), OCR_MAX_PAGES(기본 50)로 조절한다.

파일 이름이 아니라 본문으로 찾는다. 색인은 공용 DB(db.conn())의
doc_files(메타) + doc_chunks(FTS5, trigram 토크나이저로 한국어 부분일치)에 쌓인다.
변경된 파일(mtime·크기)만 다시 색인하고, 사라진 파일은 색인에서 지운다.

PDF는 pypdf가 있을 때만 읽는다. 없으면 그 파일만 건너뛰고 결과에 표시한다.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import re
import sqlite3
import time
from pathlib import Path

from . import db, nasfiles

DOC_EXT = {".txt", ".md", ".csv", ".log", ".json", ".pdf"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp"}
ALL_EXT = DOC_EXT | IMAGE_EXT
OCR_MIN_PAGE_CHARS = 20  # PDF 페이지 글자가 이보다 적으면 스캔본으로 보고 OCR 시도
MAX_FILE_BYTES = 20 * 1024 * 1024  # 파일 크기 상한
MAX_TEXT_CHARS = 2_000_000  # 추출 텍스트 상한 (청크 수 폭주 방지)
MAX_PDF_PAGES = 500
CHUNK_SIZE = 1500
CHUNK_OVERLAP = 200
DEFAULT_MAX_FILES = 2000


class _Skip(Exception):
    """이 파일은 색인하지 않고 건너뛴다 (사유를 결과에 표시)."""


def _ensure_schema() -> sqlite3.Connection:
    c = db.conn()
    c.execute(
        "CREATE TABLE IF NOT EXISTS doc_files ("
        "path TEXT PRIMARY KEY, mtime REAL NOT NULL, size INTEGER NOT NULL, indexed_at REAL NOT NULL)"
    )
    cols = [r[1] for r in c.execute("PRAGMA table_info(doc_files)").fetchall()]
    if "kind" not in cols:  # text / ocr / pdf+ocr 출처 표시용
        c.execute("ALTER TABLE doc_files ADD COLUMN kind TEXT NOT NULL DEFAULT 'text'")
    exists = c.execute("SELECT 1 FROM sqlite_master WHERE name='doc_chunks'").fetchone()
    if not exists:
        # trigram: 한국어 부분 검색이 잘 됨 (memory.py와 같은 방식). 없으면 unicode61로라도 만든다.
        tokenize = "trigram" if db.HAS_TRIGRAM else "unicode61"
        try:
            c.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS doc_chunks USING fts5("
                f"path UNINDEXED, chunk_idx UNINDEXED, text, tokenize='{tokenize}')"
            )
        except sqlite3.OperationalError:
            c.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS doc_chunks USING fts5("
                "path UNINDEXED, chunk_idx UNINDEXED, text, tokenize='unicode61')"
            )
    return c


def _chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            # 가능하면 줄 경계에서 끊는다
            cut = text.rfind("\n", start + size // 2, end)
            if cut > start:
                end = cut + 1
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= len(text):
            break
        start = max(start + 1, end - overlap)
    return chunks


def ocr_enabled() -> bool:
    return os.environ.get("OCR_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def ocr_available() -> bool:
    return ocr_enabled() and shutil.which("tesseract") is not None


def _ocr_max_pages() -> int:
    try:
        return max(1, int(os.environ.get("OCR_MAX_PAGES", "50")))
    except ValueError:
        return 50


def ocr_image(data: bytes) -> str:
    """이미지 바이트를 tesseract로 OCR한다. 엔진이 없으면 _Skip."""
    if not ocr_enabled():
        raise _Skip("OCR 꺼짐(OCR_ENABLED=0)")
    exe = shutil.which("tesseract")
    if not exe:
        raise _Skip("tesseract가 없어 OCR 건너뜀 (Docker 이미지로 다시 빌드하면 켜져요)")
    lang = os.environ.get("OCR_LANG", "kor+eng").strip() or "kor+eng"
    try:
        r = subprocess.run(
            [exe, "stdin", "stdout", "-l", lang, "--psm", "6"],
            input=data, capture_output=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise _Skip(f"OCR 실패: {e}") from e
    if r.returncode != 0:
        raise _Skip(f"OCR 실패: {r.stderr.decode('utf-8', 'replace')[:120]}")
    return r.stdout.decode("utf-8", "replace")


def _pdf_text_and_ocr(data: bytes) -> tuple[str, str]:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise _Skip("pypdf가 없어 PDF를 건너뜀") from e
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise _Skip("암호가 걸린 PDF")
        pages = reader.pages[:MAX_PDF_PAGES]
        parts: list[str] = []
        ocr_pages = 0
        ocr_failed = ""
        for page in pages:
            text = page.extract_text() or ""
            if len(text.strip()) < OCR_MIN_PAGE_CHARS and ocr_pages < _ocr_max_pages():
                # 스캔본 페이지: 박힌 이미지를 꺼내 OCR
                try:
                    imgs = list(page.images)
                except Exception:  # noqa: BLE001
                    imgs = []
                for img in imgs[:3]:
                    try:
                        got = ocr_image(img.data)
                    except _Skip as e:
                        ocr_failed = str(e)
                        break
                    if got.strip():
                        text = (text + "\n" + got).strip()
                        ocr_pages += 1
            parts.append(text)
    except _Skip:
        raise
    except Exception as e:  # noqa: BLE001 - 깨진 PDF 하나가 전체 색인을 막으면 안 됨
        raise _Skip(f"PDF 읽기 실패: {str(e)[:100]}") from e
    joined = "\n".join(parts)
    if ocr_pages:
        return joined, "pdf+ocr"
    if len(joined.strip()) < OCR_MIN_PAGE_CHARS and ocr_failed:
        raise _Skip(f"스캔 PDF인데 {ocr_failed}")
    return joined, "text"


def _extract(p: Path, data: bytes) -> tuple[str, str]:
    """(본문, 종류 text/ocr/pdf+ocr)."""
    ext = p.suffix.lower()
    if ext == ".pdf":
        return _pdf_text_and_ocr(data)
    if ext in IMAGE_EXT:
        return ocr_image(data), "ocr"
    for enc in ("utf-8", "cp949"):
        try:
            return data.decode(enc), "text"
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace"), "text"


def _extract_text(p: Path, data: bytes) -> str:
    return _extract(p, data)[0]


def _rel(p: Path, root: Path) -> str:
    return "/" + p.relative_to(root).as_posix()


def _candidates(base: Path, max_files: int) -> tuple[list[Path], bool]:
    """색인 대상 파일 목록과 상한 도달(truncated) 여부."""
    if base.is_file():
        return ([base] if base.suffix.lower() in ALL_EXT else []), False
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in nasfiles.SKIP_DIRS and not d.startswith("@"))
        for name in sorted(filenames):
            if Path(name).suffix.lower() not in ALL_EXT:
                continue
            if len(out) >= max_files:
                return out, True
            out.append(Path(dirpath) / name)
    return out, False


def index_documents(folder: str = "", max_files: int = DEFAULT_MAX_FILES) -> dict:
    """folder(NAS 루트 기준 상대 경로, 비우면 전체) 아래 문서를 색인한다.

    반환: {indexed, updated, deleted, skipped, unchanged, truncated, skipped_files}
    - indexed: 새로 색인, updated: 바뀐 파일 재색인, deleted: 사라진 파일 색인 제거
    - skipped: 크기 초과·읽기 실패·pypdf 없는 PDF 등 (사유는 skipped_files에 최대 50개)
    - truncated: max_files 상한에 닿아 다 못 봄 (이때는 삭제 정리를 하지 않음)

    경로 탈출은 nasfiles.safe_path가 막는다 (NasError).
    """
    max_files = max(1, int(max_files))
    base = nasfiles.safe_path(folder)
    root = nasfiles.root()
    if not base.exists():
        raise nasfiles.NasError(f"폴더가 없어요: {folder or '/'}")
    c = _ensure_schema()
    prefix = "" if base == root else _rel(base, root)

    # 삭제 정리 범위는 이번에 본 폴더 안으로 한정한다
    if prefix:
        like = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"
        rows = c.execute(
            "SELECT path, mtime, size FROM doc_files WHERE path=? OR path LIKE ? ESCAPE '\\'",
            (prefix, like),
        ).fetchall()
    else:
        rows = c.execute("SELECT path, mtime, size FROM doc_files").fetchall()
    existing = {r["path"]: (r["mtime"], r["size"]) for r in rows}

    candidates, truncated = _candidates(base, max_files)
    counts = {"indexed": 0, "updated": 0, "deleted": 0, "skipped": 0, "unchanged": 0}
    skipped_files: list[dict] = []
    seen: set[str] = set()

    def skip(rel: str, reason: str) -> None:
        counts["skipped"] += 1
        if len(skipped_files) < 50:
            skipped_files.append({"path": rel, "reason": reason})

    for p in candidates:
        rel = _rel(p, root)
        seen.add(rel)
        try:
            st = p.stat()
        except OSError:
            skip(rel, "파일 정보를 읽을 수 없음")
            continue
        resolved = p.resolve()
        if resolved != root and root not in resolved.parents:
            skip(rel, "NAS 폴더 밖을 가리키는 링크")
            continue
        if st.st_size > MAX_FILE_BYTES:
            skip(rel, f"파일이 너무 큼 ({st.st_size // (1024 * 1024)}MB > {MAX_FILE_BYTES // (1024 * 1024)}MB)")
            continue
        prev = existing.get(rel)
        if prev is not None and prev == (st.st_mtime, st.st_size):
            counts["unchanged"] += 1
            continue
        try:
            data = p.read_bytes()
            text, kind = _extract(p, data)
        except _Skip as e:
            skip(rel, str(e))
            continue
        except OSError as e:
            skip(rel, f"읽기 실패: {e.strerror or e}")
            continue
        chunks = _chunk_text(text[:MAX_TEXT_CHARS])
        with db.write_tx() as tx:
            tx.execute("DELETE FROM doc_chunks WHERE path=?", (rel,))
            tx.executemany(
                "INSERT INTO doc_chunks(path, chunk_idx, text) VALUES (?,?,?)",
                [(rel, str(i), chunk) for i, chunk in enumerate(chunks)],
            )
            tx.execute(
                "INSERT INTO doc_files(path, mtime, size, indexed_at, kind) VALUES (?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET mtime=excluded.mtime, size=excluded.size, "
                "indexed_at=excluded.indexed_at, kind=excluded.kind",
                (rel, st.st_mtime, st.st_size, time.time(), kind),
            )
        counts["updated" if prev is not None else "indexed"] += 1

    if not truncated:
        gone = [path for path in existing if path not in seen]
        if gone:
            with db.write_tx() as tx:
                tx.executemany("DELETE FROM doc_chunks WHERE path=?", [(g,) for g in gone])
                tx.executemany("DELETE FROM doc_files WHERE path=?", [(g,) for g in gone])
            counts["deleted"] = len(gone)

    return {**counts, "truncated": truncated, "skipped_files": skipped_files}


def _terms(query: str) -> list[str]:
    return [t for t in re.split(r"\s+", (query or "").strip()) if t]


def _like_snippet(text: str, terms: list[str], width: int = 90) -> str:
    low = text.lower()
    pos = -1
    for t in terms:
        pos = low.find(t.lower())
        if pos >= 0:
            break
    if pos < 0:
        return " ".join(text[: width * 2].split()) + ("…" if len(text) > width * 2 else "")
    lo, hi = max(0, pos - width), min(len(text), pos + width)
    return ("…" if lo else "") + " ".join(text[lo:hi].split()) + ("…" if hi < len(text) else "")


def search(query: str, limit: int = 10) -> list[dict]:
    """색인된 문서 본문 검색. [{path, chunk(청크 번호), text(청크 본문), snippet, score}].

    세 글자 이상 단어는 FTS5 trigram 부분일치, 두 글자 이하 단어는 LIKE로 보충한다
    (memory.search와 같은 방식). 단어가 여럿이면 OR로 찾고 관련도(bm25) 순으로 준다.
    """
    terms = _terms(query)
    if not terms:
        return []
    limit = max(1, min(int(limit), 50))
    c = _ensure_schema()
    out: list[dict] = []
    seen: set[tuple[str, int]] = set()

    kinds = {r["path"]: r["kind"] for r in c.execute("SELECT path, kind FROM doc_files").fetchall()}

    def add(path: str, chunk_idx, text: str, snippet: str, score: float | None) -> None:
        key = (path, int(chunk_idx))
        if key in seen:
            return
        seen.add(key)
        out.append(
            {
                "path": path,
                "chunk": int(chunk_idx),
                "text": text,
                "snippet": " ".join((snippet or "").split()),
                "score": score,
                "kind": kinds.get(path, "text"),
            }
        )

    long_terms = [t.replace('"', "") for t in terms if len(t) >= 3]
    long_terms = [t for t in long_terms if t]
    if long_terms:
        match = " OR ".join(f'"{t}"' for t in long_terms)
        try:
            rows = c.execute(
                "SELECT path, chunk_idx, text, snippet(doc_chunks, 2, '[', ']', '…', 24) AS snip, "
                "bm25(doc_chunks) AS score FROM doc_chunks WHERE doc_chunks MATCH ? "
                "ORDER BY bm25(doc_chunks) LIMIT ?",
                (match, limit),
            ).fetchall()
            for r in rows:
                add(r["path"], r["chunk_idx"], r["text"], r["snip"], r["score"])
        except sqlite3.OperationalError:
            pass  # 이상한 쿼리는 아래 LIKE로만 찾는다
    if len(out) < limit:
        cond = " OR ".join(["text LIKE ? ESCAPE '\\'"] * len(terms))
        params = ["%" + t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for t in terms]
        rows = c.execute(
            f"SELECT path, chunk_idx, text FROM doc_chunks WHERE {cond} "
            "ORDER BY path, CAST(chunk_idx AS INTEGER) LIMIT ?",
            (*params, limit * 2),
        ).fetchall()
        for r in rows:
            if len(out) >= limit:
                break
            add(r["path"], r["chunk_idx"], r["text"], _like_snippet(r["text"], terms), None)
    return out[:limit]


def stats() -> dict:
    """색인 현황 {files, chunks}."""
    c = _ensure_schema()
    files = c.execute("SELECT COUNT(*) FROM doc_files").fetchone()[0]
    chunks = c.execute("SELECT COUNT(*) FROM doc_chunks").fetchone()[0]
    return {"files": files, "chunks": chunks}


def fmt(results: list[dict]) -> str:
    """검색 결과를 출처 경로와 함께 한국어 마크다운으로."""
    if not results:
        return "문서 검색 결과가 없어요. (색인이 안 됐으면 먼저 문서 색인을 실행하세요.)"
    lines = ["## NAS 문서 검색 결과", ""]
    for i, r in enumerate(results, 1):
        label = " · OCR" if "ocr" in str(r.get("kind") or "") else ""
        lines.append(f"{i}. **{r['path']}** (청크 {r['chunk']}{label})")
        if r.get("snippet"):
            lines.append(f"   > {r['snippet']}")
    return "\n".join(lines)


def fmt_index(result: dict) -> str:
    """index_documents 결과를 한국어 한 줄 요약으로."""
    line = (
        f"문서 색인 완료: 새로 {result['indexed']}개, 갱신 {result['updated']}개, "
        f"삭제 {result['deleted']}개, 그대로 {result['unchanged']}개, 건너뜀 {result['skipped']}개"
    )
    if result.get("truncated"):
        line += "\n⚠️ 파일 수 상한에 닿아 일부만 봤어요. 폴더를 나눠 색인하세요."
    for s in result.get("skipped_files", [])[:10]:
        line += f"\n- 건너뜀 {s['path']}: {s['reason']}"
    return line
