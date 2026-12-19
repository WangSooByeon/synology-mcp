import os
import time

import pytest
from PIL import Image, ImageDraw, ImageEnhance

from app import photos


def _jpg(path, exif_date=None, color=(255, 0, 0)):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", (8, 8), color)
    ex = Image.Exif()
    if exif_date:
        ex.get_ifd(0x8769)[36867] = exif_date
    im.save(path, exif=ex)


@pytest.fixture
def lib(tmp_path, setting, data_dir):
    root = tmp_path / "photos"
    _jpg(root / "inbox" / "IMG_0001.jpg", "2023:12:25 10:11:12")
    _jpg(root / "inbox" / "KakaoTalk_20240301_090000123.jpg", color=(0, 255, 0))
    p = root / "inbox" / "random.jpg"
    _jpg(p, color=(0, 0, 255))
    t = time.mktime((2022, 5, 5, 12, 0, 0, 0, 0, -1))
    os.utime(p, (t, t))
    (root / "inbox" / "@eaDir").mkdir()
    (root / "inbox" / "note.txt").write_text("not media")
    setting(photo_root=str(root))
    return root


def test_taken_at(lib):
    assert photos.taken_at(lib / "inbox" / "IMG_0001.jpg")[1] == "exif"
    d, src = photos.taken_at(lib / "inbox" / "KakaoTalk_20240301_090000123.jpg")
    assert src == "filename" and (d.year, d.month, d.day) == (2024, 3, 1)
    assert photos.taken_at(lib / "inbox" / "random.jpg")[1] == "mtime"


def test_organize_plan_apply_undo(lib):
    before = sorted(str(p.relative_to(lib)) for p in lib.rglob("*.jpg"))
    plan = photos.plan_organize("/inbox", "/정리", rename=True)
    dsts = sorted(m["dst"] for m in plan["moves"])
    assert dsts == ["/정리/2022/2022-05/20220505_120000.jpg", "/정리/2023/2023-12/20231225_101112.jpg",
                    "/정리/2024/2024-03/20240301_090000.jpg"]
    # 계획만으로는 아무것도 안 바뀜
    assert sorted(str(p.relative_to(lib)) for p in lib.rglob("*.jpg")) == before
    r = photos.apply(plan["id"])
    assert r["moved"] == 3 and (lib / "정리/2023/2023-12/20231225_101112.jpg").exists()
    with pytest.raises(photos.PhotoError, match="이미"):
        photos.apply(plan["id"])
    u = photos.undo(plan["id"])
    assert u["restored"] == 3
    assert sorted(str(p.relative_to(lib)) for p in lib.rglob("*.jpg")) == before
    assert not (lib / "정리").exists()  # 빈 폴더 정리


def test_duplicates_never_delete(lib):
    import shutil

    shutil.copy(lib / "inbox" / "IMG_0001.jpg", lib / "inbox" / "IMG_0001 (1).jpg")
    (lib / "backup").mkdir()
    shutil.copy(lib / "inbox" / "IMG_0001.jpg", lib / "backup" / "IMG_0001.jpg")
    plan = photos.plan_duplicates("")
    assert plan["info"]["groups"] == 1 and len(plan["moves"]) == 2
    kept = {m["keep"] for m in plan["moves"]}
    assert kept == {"/inbox/IMG_0001.jpg"}  # "(1)" 사본이 아닌, 경로가 짧은 쪽을 남김
    total = len(list(lib.rglob("*.jpg")))
    photos.apply(plan["id"])
    assert len(list(lib.rglob("*.jpg"))) == total  # 지워진 파일 없음
    assert (lib / "_중복확인" / "inbox" / "IMG_0001 (1).jpg").exists()
    assert (lib / "_중복확인" / "backup" / "IMG_0001.jpg").exists()


def test_path_escape(lib):
    with pytest.raises(photos.PhotoError):
        photos.plan_organize("../../")
    with pytest.raises(photos.PhotoError):
        photos.load_plan("../../etc")


def _pattern(size=(240, 180), different=False):
    """단색이 아닌, dhash가 의미를 갖는 테스트 이미지."""
    w, h = size
    im = Image.new("RGB", size, (220, 220, 220) if different else (30, 30, 30))
    d = ImageDraw.Draw(im)

    def box(x0, y0, x1, y1, color):
        d.rectangle([x0 * w, y0 * h, x1 * w, y1 * h], fill=color)

    if different:  # 전혀 다른 배치: 세로 줄무늬
        for i in range(6):
            box(i / 6, 0, (i + 0.5) / 6, 1, (20, 20, 20) if i % 2 else (240, 240, 240))
    else:
        box(0, 0, 0.45, 0.6, (230, 230, 230))
        box(0.55, 0.1, 1, 0.45, (120, 120, 120))
        d.ellipse([0.15 * w, 0.55 * h, 0.6 * w, 0.95 * h], fill=(200, 200, 200))
        box(0.7, 0.6, 0.95, 0.9, (60, 60, 60))
    return im


@pytest.fixture
def similar_lib(lib):
    """원본 + 완전일치 사본 + 리사이즈본 + 밝기/재압축본 + 전혀 다른 사진."""
    import shutil

    folder = lib / "similar"
    folder.mkdir()
    orig = _pattern()
    orig.save(folder / "photo.jpg", quality=95)
    shutil.copy(folder / "photo.jpg", folder / "photo (1).jpg")
    orig.resize((120, 90)).save(folder / "photo_small.jpg", quality=90)
    ImageEnhance.Brightness(orig).enhance(1.15).save(folder / "photo_bright.jpg", quality=60)
    _pattern(different=True).save(folder / "other.jpg", quality=95)
    return folder


def test_perceptual_hash(tmp_path):
    orig = _pattern()
    orig.save(tmp_path / "orig.jpg", quality=95)
    orig.resize((120, 90)).save(tmp_path / "small.jpg", quality=90)
    ImageEnhance.Brightness(orig).enhance(1.15).save(tmp_path / "bright.jpg", quality=60)
    _pattern(different=True).save(tmp_path / "other.jpg", quality=95)
    # EXIF 회전: 픽셀은 돌려 저장하고 Orientation=6이면 원래대로 보고 해시해야 한다
    ex = Image.Exif()
    ex[274] = 6
    orig.transpose(Image.Transpose.ROTATE_90).save(tmp_path / "rot.jpg", quality=95, exif=ex)
    (tmp_path / "bad.jpg").write_bytes(b"not an image")

    h = photos.perceptual_hash(tmp_path / "orig.jpg")
    assert h is not None and 0 <= h < 2**64
    assert photos.hamming_distance(h, photos.perceptual_hash(tmp_path / "small.jpg")) <= 6
    assert photos.hamming_distance(h, photos.perceptual_hash(tmp_path / "bright.jpg")) <= 6
    assert photos.hamming_distance(h, photos.perceptual_hash(tmp_path / "rot.jpg")) <= 6
    assert photos.hamming_distance(h, photos.perceptual_hash(tmp_path / "other.jpg")) > 6
    assert photos.perceptual_hash(tmp_path / "bad.jpg") is None
    assert photos.perceptual_hash(tmp_path / "missing.jpg") is None


def test_similar_duplicates(lib, similar_lib):
    plan = photos.plan_duplicates("/similar", similar=True)
    assert plan["info"]["exact_groups"] == 1
    assert plan["info"]["similar_groups"] == 1
    assert plan["info"]["groups"] == 2
    by_src = {m["src"]: m for m in plan["moves"]}
    # 완전일치 사본과 유사본(리사이즈/밝기)만 이동 대상, 다른 사진은 제외
    assert set(by_src) == {
        "/similar/photo (1).jpg",
        "/similar/photo_small.jpg",
        "/similar/photo_bright.jpg",
    }
    assert by_src["/similar/photo (1).jpg"]["match"] == "exact"
    for name in ("photo_small.jpg", "photo_bright.jpg"):
        move = by_src[f"/similar/{name}"]
        assert move["match"] == "similar" and move["distance"] <= 6
    # 해상도 가장 높고 파일도 큰 원본을 남김
    assert {m["keep"] for m in plan["moves"]} == {"/similar/photo.jpg"}
    text = photos.fmt_plan(plan)
    assert "[완전일치]" in text and "[유사]" in text

    total = len(list(lib.rglob("*.jpg")))
    photos.apply(plan["id"])
    assert len(list(lib.rglob("*.jpg"))) == total  # 지워진 파일 없음
    assert (similar_lib / "photo.jpg").exists() and (similar_lib / "other.jpg").exists()
    assert (lib / "_중복확인" / "similar" / "photo_small.jpg").exists()
    photos.undo(plan["id"])
    assert (similar_lib / "photo_small.jpg").exists()
    assert (similar_lib / "photo_bright.jpg").exists()
    assert (similar_lib / "photo (1).jpg").exists()


def test_duplicates_exact_only_by_default(similar_lib):
    plan = photos.plan_duplicates("/similar")
    assert plan["info"]["exact_groups"] == 1 and plan["info"]["similar_groups"] == 0
    assert [m["src"] for m in plan["moves"]] == ["/similar/photo (1).jpg"]
    assert plan["moves"][0]["match"] == "exact"


def test_similar_threshold_and_cap(similar_lib, monkeypatch):
    with pytest.raises(photos.PhotoError, match="similar_threshold"):
        photos.plan_duplicates("/similar", similar=True, similar_threshold=99)
    monkeypatch.setattr(photos, "MAX_SIMILAR_FILES", 2)
    with pytest.raises(photos.PhotoError, match="유사 사진 탐지"):
        photos.plan_duplicates("/similar", similar=True)
    # 상한은 유사 탐지에만 걸리고 완전일치 탐지는 그대로 동작
    assert photos.plan_duplicates("/similar")["info"]["exact_groups"] == 1
