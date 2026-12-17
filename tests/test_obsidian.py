import pytest

from app import nasfiles, obsidian


@pytest.fixture
def vault(tmp_path, setting, monkeypatch):
    root = tmp_path / "nas"
    (root / "MCP").mkdir(parents=True)
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"))
    monkeypatch.delenv("OBSIDIAN_DIR", raising=False)
    return root / "MCP" / "옵시디언"


def test_write_read_search(vault):
    assert "새 노트" in obsidian.write("진행 기록", "# 진행 기록\n## 12-17\n- 카톡 알림 성공", mode="new")
    assert (vault / "진행 기록.md").exists()
    with pytest.raises(nasfiles.NasError):
        obsidian.write("진행 기록", "x", mode="new")
    obsidian.write("[[진행 기록]]", "## 12-18\n- 피클 연결")
    text = obsidian.read("진행 기록")
    assert "카톡 알림 성공" in text and text.rstrip().endswith("피클 연결")
    obsidian.write("로봇청소기 비교", "로보락 S8 추천", folder="쇼핑")
    assert obsidian.read("로봇청소기 비교") == "로보락 S8 추천\n"
    hits = obsidian.search("피클")
    assert hits[0]["note"] == "진행 기록" and "피클 연결" in hits[0]["lines"][0]
    names = [i["note"] for i in obsidian.list_notes()]
    assert set(names) == {"진행 기록", "쇼핑/로봇청소기 비교"}


def test_replace_keeps_backup_and_stays_inside(vault):
    obsidian.write("메모", "옛날 내용", mode="new")
    obsidian.write("메모", "새 내용", mode="replace")
    assert obsidian.read("메모") == "새 내용\n"
    backups = list((vault / ".trash").glob("메모 *.md"))
    assert backups and backups[0].read_text() == "옛날 내용\n"
    assert "메모" not in [i["note"] for i in obsidian.list_notes() if i["note"].startswith(".trash")]
    with pytest.raises(nasfiles.NasError):
        obsidian.write("../../밖", "x", mode="new")
    with pytest.raises(nasfiles.NasError):
        obsidian.read("없는 노트")
