from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import notesweb, obsidian


def _client():
    app = Starlette(routes=[
        Route("/notes", notesweb.notes_home), Route("/notes/view", notesweb.notes_view),
        Route("/notes/login", notesweb.notes_login, methods=["POST"]), Route("/notes/logout", notesweb.notes_logout),
        Route("/notes/edit", notesweb.notes_edit), Route("/notes/append", notesweb.notes_append, methods=["POST"]),
        Route("/notes/save", notesweb.notes_save, methods=["POST"]), Route("/notes/new", notesweb.notes_new, methods=["POST"]),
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
    # 쓰기: csrf 없으면 거절
    assert c.post("/notes/append", data={"n": "홈", "content": "해킹"}).status_code == 403
    import re as _re
    csrf = _re.search(r'name="csrf" value="([^"]+)"', v).group(1)
    r = c.post("/notes/append", data={"csrf": csrf, "n": "홈", "content": "- 피클이 덧붙임"})
    assert r.status_code == 200 and "피클이 덧붙임" in r.text
    c.post("/notes/save", data={"csrf": csrf, "n": "진행 기록", "content": "새로 고침"})
    assert obsidian.read("진행 기록") == "새로 고침\n"
    assert list((tmp_path / "nas" / "MCP" / "옵시디언" / ".trash").glob("진행 기록 *.md"))
    r = c.post("/notes/new", data={"csrf": csrf, "n": "쇼핑/청소기", "content": "로보락"})
    assert "로보락" in r.text and obsidian.read("청소기") == "로보락\n"
    assert "로보락" in c.get("/notes/edit", params={"n": "청소기"}).text
    c.get("/notes/logout")
    assert "로그인" in c.get("/notes").text


def test_notes_only_account(tmp_path, setting, monkeypatch, data_dir):
    from app import users
    root = tmp_path / "nas"
    (root / "MCP").mkdir(parents=True)
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"))
    monkeypatch.delenv("OBSIDIAN_DIR", raising=False)
    users.add("pickle", ["notes"], password="pickle-pass-1")
    users.add("mom", ["research"], password="mom-pass-12")
    c = _client()
    assert c.post("/notes/login", data={"username": "mom", "password": "mom-pass-12"}).status_code == 403
    ok = c.post("/notes/login", data={"username": "pickle", "password": "pickle-pass-1"}, follow_redirects=False)
    assert ok.status_code == 303
    u = users.get("pickle")
    assert u.can("notes") and not u.can("nas_files") and not u.can("research")
    assert users.User(name="x", token="t", perms=["nas_files"]).can("notes")
