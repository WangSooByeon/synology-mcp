import os
import time

import pytest
from PIL import Image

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
