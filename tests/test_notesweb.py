from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import notesweb, obsidian


def _client():
    app = Starlette(routes=[
        Route("/notes", notesweb.notes_home), Route("/notes/view", notesweb.notes_view),
        Route("/notes/login", notesweb.notes_login, methods=["POST"]), Route("/notes/logout", notesweb.notes_logout),
    ])
    return TestClient(app, base_url="http://localhost")


def test_notes_page(tmp_path, setting, monkeypatch, data_dir):
    root = tmp_path / "nas"
    (root / "MCP").mkdir(parents=True)
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"), owner_id="admin", owner_password="pw-1234")
    monkeypatch.delenv("OBSIDIAN_DIR", raising=False)
    obsidian.write("홈", "# 홈\n- [[진행 기록]]\n- [ ] 할 일\n<script>alert(1)</script>", mode="new")
    obsidian.write("진행 기록", "## 12-17\n| a | b |\n|---|---|\n| 카톡 | 성공 |", mode="new")
    c = _client()
    assert "로그인" in c.get("/notes").text
    assert "진행 기록" not in c.get("/notes/view", params={"n": "진행 기록"}).text
    bad = c.post("/notes/login", data={"username": "admin", "password": "x"}, follow_redirects=False)
    assert bad.status_code == 401
    ok = c.post("/notes/login", data={"username": "admin", "password": "pw-1234"}, follow_redirects=False)
    assert ok.status_code == 303 and "httponly" in ok.headers["set-cookie"].lower()
    home = c.get("/notes")
    assert "진행 기록" in home.text and "홈" in home.text
    v = c.get("/notes/view", params={"n": "홈"}).text
    assert '/notes/view?n=%EC%A7%84' in v and "☐" in v
    assert "<script>" not in v and "&lt;script&gt;" in v
    assert "<table>" in c.get("/notes/view", params={"n": "진행 기록"}).text
    s = c.get("/notes", params={"q": "카톡"}).text
    assert "진행 기록" in s and "성공" in s
    assert c.get("/notes/view", params={"n": "../../etc/passwd"}).status_code == 404
    c.get("/notes/logout")
    assert "로그인" in c.get("/notes").text
