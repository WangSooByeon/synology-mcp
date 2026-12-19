"""NAS 건강 알림, 문서 OCR 색인, 사진 의미 검색 테스트. 네트워크 없음."""

import asyncio
import io

import pytest

from app import docsearch, nas_health, nasfiles, photo_semantic
from app.config import settings


# ---- NAS 건강 이상 알림 ----

def _status(vol_pct=50, smart="normal", disk_temp=35, sys_temp=40, vol_status="normal"):
    total = 100 * 1024**3
    return {
        "system": {"model": "DS918+", "firmware_ver": "7.2", "up_time": "1d", "sys_temp": sys_temp},
        "util": {"cpu": {"user_load": 5}, "memory": {"real_usage": 30}},
        "storage": {
            "volumes": [{"display_name": "volume1", "status": vol_status,
                         "size": {"total": total, "used": total * vol_pct // 100}}],
            "disks": [{"longName": "Drive 1", "model": "WD", "temp": disk_temp,
                       "status": "normal", "smart_status": smart}],
        },
        "errors": [],
    }


def test_health_evaluate_thresholds():
    from app import dsm

    assert nas_health.evaluate(dsm.summarize(_status())) == {}
    issues = nas_health.evaluate(dsm.summarize(_status(vol_pct=95, smart="failing", disk_temp=55)))
    assert set(issues) == {"volume:volume1", "smart:Drive 1", "disk_temp:Drive 1"}
    assert "95%" in issues["volume:volume1"]


def test_health_alert_once_and_recovery(data_dir):
    sent = []

    def notify_fn(title, body, user="owner"):
        sent.append((title, body))

    bad = lambda: _status(vol_pct=95)  # noqa: E731
    good = lambda: _status(vol_pct=50)  # noqa: E731

    r1 = asyncio.run(nas_health.check_once(status_fn=bad, notify_fn=notify_fn))
    assert len(r1["new"]) == 1 and len(sent) == 1 and "이상" in sent[0][0]

    # 같은 이상이 계속돼도 다시 알리지 않는다
    r2 = asyncio.run(nas_health.check_once(status_fn=bad, notify_fn=notify_fn))
    assert r2["new"] == {} and len(sent) == 1
    assert nas_health.active_issues()

    # 정상 복귀 시 1회 알림
    r3 = asyncio.run(nas_health.check_once(status_fn=good, notify_fn=notify_fn))
    assert len(r3["recovered"]) == 1 and len(sent) == 2 and "복귀" in sent[1][0]
    assert nas_health.active_issues() == {}

    # 조회 실패는 상태를 건드리지 않는다 (복귀 오인 방지)
    asyncio.run(nas_health.check_once(status_fn=bad, notify_fn=notify_fn))

    def boom():
        raise RuntimeError("DSM 연결 실패")

    with pytest.raises(RuntimeError):
        asyncio.run(nas_health.check_once(status_fn=boom, notify_fn=notify_fn))
    assert nas_health.active_issues()  # 이상 상태 유지


# ---- 문서 OCR ----

@pytest.fixture
def nas(tmp_path, setting, data_dir):
    root = tmp_path / "nas"
    (root / "docs").mkdir(parents=True)
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"))
    return root


def test_ocr_image_document_indexed(nas, monkeypatch):
    (nas / "docs" / "영수증.png").write_bytes(b"\x89PNG fake")
    (nas / "docs" / "메모.txt").write_text("일반 메모", encoding="utf-8")
    monkeypatch.setattr(docsearch, "ocr_image", lambda data: "제주여행 항공권 영수증 120000원")

    r = docsearch.index_documents()
    assert r["indexed"] == 2 and r["skipped"] == 0
    hits = docsearch.search("항공권")
    assert [h["path"] for h in hits] == ["/docs/영수증.png"]
    assert hits[0]["kind"] == "ocr"
    assert "OCR" in docsearch.fmt(hits)


def test_ocr_unavailable_skips_with_reason(nas, monkeypatch):
    (nas / "docs" / "스캔.jpg").write_bytes(b"\xff\xd8 fake")
    monkeypatch.setattr(docsearch.shutil, "which", lambda name: None)
    r = docsearch.index_documents()
    assert r["skipped"] == 1
    assert "tesseract" in r["skipped_files"][0]["reason"]


def test_scanned_pdf_ocr(nas, monkeypatch):
    # 글자 없는 PDF에 이미지 한 장을 박아 스캔본처럼 만든다
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

    writer = PdfWriter()
    page = writer.add_blank_page(200, 200)
    img = DecodedStreamObject()
    img.set_data(b"\xff\x00\x00" * 4)
    img.update({
        NameObject("/Type"): NameObject("/XObject"),
        NameObject("/Subtype"): NameObject("/Image"),
        NameObject("/Width"): NumberObject(2),
        NameObject("/Height"): NumberObject(2),
        NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
        NameObject("/BitsPerComponent"): NumberObject(8),
    })
    resources = DictionaryObject()
    xobjects = DictionaryObject()
    xobjects[NameObject("/Im1")] = writer._add_object(img)
    resources[NameObject("/XObject")] = xobjects
    page[NameObject("/Resources")] = resources
    buf = io.BytesIO()
    writer.write(buf)
    (nas / "docs" / "계약서.pdf").write_bytes(buf.getvalue())
    monkeypatch.setattr(docsearch, "ocr_image", lambda data: "임대차 계약서 보증금 안내")

    r = docsearch.index_documents()
    assert r["indexed"] == 1, r
    hits = docsearch.search("보증금")
    assert hits and hits[0]["kind"] == "pdf+ocr"


# ---- 사진 의미 검색 ----

@pytest.fixture
def photos_dir(tmp_path, setting, data_dir):
    root = tmp_path / "photos"
    (root / "2025" / "제주").mkdir(parents=True)
    setting(photo_root=str(root))
    from PIL import Image

    for name, color in (("IMG_20250701_120000.jpg", (0, 100, 200)), ("IMG_20250101_090000.jpg", (200, 200, 200))):
        Image.new("RGB", (64, 48), color).save(root / "2025" / "제주" / name)
    return root


def test_photo_semantic_index_and_search(photos_dir):
    # scan()은 경로순이라 20250101(겨울) 사진이 먼저 색인된다
    descriptions = iter(["눈 덮인 산 정상 사진. 태그: 설경, 등산",
                         "푸른 바다와 해변에서 찍은 사진. 태그: 바다, 해변, 여름"])
    r = asyncio.run(photo_semantic.index_photos(describe_fn=lambda thumb: next(descriptions)))
    assert r["scanned"] == 2 and r["described"] == 2 and r["remaining"] == 0

    hits = photo_semantic.search("바다에서 찍은 사진")
    assert hits and "20250701" in hits[0]["path"]
    # 동의어: 해수욕장으로 찾아도 바다 사진이 나온다
    assert photo_semantic.search("해수욕장")
    # 재색인하면 그대로 (점진적)
    r2 = asyncio.run(photo_semantic.index_photos(describe_fn=lambda thumb: "새 설명"))
    assert r2["unchanged"] == 2 and r2["described"] == 0
    assert photo_semantic.stats() == {"total": 2, "described": 2, "pending": 0}


def test_photo_semantic_incremental_and_metadata_only(photos_dir, monkeypatch):
    # 한 번에 1장만 AI 설명 → 나머지는 다음 호출에서 이어서
    r = asyncio.run(photo_semantic.index_photos(max_photos=1, describe_fn=lambda thumb: "바다 사진"))
    assert r["described"] == 1 and r["remaining"] == 1
    r2 = asyncio.run(photo_semantic.index_photos(max_photos=1, describe_fn=lambda thumb: "산 사진"))
    assert r2["described"] == 1 and r2["remaining"] == 0

    # API 키 없으면 메타데이터만 색인하고 안내
    monkeypatch.setattr(photo_semantic.gemini, "configured", lambda: False)
    from app import db

    db.conn().execute("DELETE FROM photo_semantic")
    db.conn().execute("DELETE FROM photo_semantic_fts")
    r3 = asyncio.run(photo_semantic.index_photos())
    assert r3["ai_available"] is False and r3["metadata_only"] == 2
    assert "GEMINI_API_KEY" in photo_semantic.fmt_index(r3)
    # 폴더명·촬영일로도 찾힌다
    assert photo_semantic.search("제주")
    assert settings is not None and nasfiles is not None
