from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app import admin, agent, chat_web, notify, server, users

OWNER_LOGIN = {"username": "admin", "password": "pw-1234"}
MOM_LOGIN = {"username": "엄마", "password": "haha1234"}


def _client() -> TestClient:
    app = Starlette(routes=[
        Route("/chat", chat_web.chat_page),
        Route("/chat/manifest.json", chat_web.chat_manifest),
        Route("/chat/icon.svg", chat_web.chat_icon),
        Route("/chat/style.css", chat_web.chat_css),
        Route("/chat/app.js", chat_web.chat_js),
        Route("/chat/sw.js", chat_web.chat_sw),
        Route("/api/chat/login", chat_web.api_login, methods=["POST"]),
        Route("/api/chat/me", chat_web.api_me),
        Route("/api/chat/logout", chat_web.api_logout, methods=["POST"]),
        Route("/api/chat/history", chat_web.api_history),
        Route("/api/chat/alerts-count", chat_web.api_alerts_count),
        Route("/api/chat/alerts", chat_web.api_alerts),
        Route("/api/chat/alerts/read", chat_web.api_alerts_read, methods=["POST"]),
        Route("/api/chat/message", chat_web.api_message, methods=["POST", "DELETE"]),
    ])
    return TestClient(app, base_url="http://localhost")


def _setup(setting, data_dir):
    setting(admin_api_token="adm-token-1234", owner_id="admin", owner_password="pw-1234", public_url="")
    chat_web._sessions.clear()
    chat_web._fails.clear()
    chat_web._busy.clear()
    admin._chat_busy.clear()


def _fake_chat(monkeypatch, reply="안녕하세요! 도와드릴게요.", model="gemini-3-flash", engine="gemini",
               tools=None, error=None, calls=None):
    async def fake(user, history, text, **kw):
        if calls is not None:
            calls.append({"user": user.name, "perms": list(user.perms), "history": list(history),
                          "text": text, **kw})
        if error is not None:
            raise error
        return agent.ChatResult(reply=reply, engine=engine, model=model,
                                tools_used=list(tools or []), elapsed_ms=12)
    monkeypatch.setattr(agent, "chat", fake)


# ---- 페이지·PWA 자산 ---------------------------------------------------------------

def test_chat_page_shows_login_screen_without_cookie(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    r = c.get("/chat")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    t = r.text
    assert "NAS AI" in t and "로그인" in t
    assert 'data-logged-in="0"' in t
    assert 'rel="manifest" href="/chat/manifest.json"' in t
    assert "홈 화면에 추가" in t
    assert "Content-Security-Policy" in r.headers
    assert "no-store" in r.headers["cache-control"]
    # 로그인 안 했으면 채팅 입력창은 없다
    assert 'id="chat-form"' not in t


def test_chat_manifest_and_icon(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    m = c.get("/chat/manifest.json")
    assert m.status_code == 200
    assert "manifest+json" in m.headers["content-type"]
    j = m.json()
    assert j["name"] == "NAS AI" and j["short_name"] == "NAS AI"
    assert j["start_url"] == "/chat" and j["display"] == "standalone"
    assert j["background_color"] and j["theme_color"]
    icons = [i["src"] for i in j["icons"]]
    assert "/chat/icon.svg" in icons

    ic = c.get("/chat/icon.svg")
    assert ic.status_code == 200
    assert "image/svg+xml" in ic.headers["content-type"]
    assert ic.text.lstrip().startswith("<svg") and "</svg>" in ic.text
    for path in ("/chat/style.css", "/chat/app.js", "/chat/sw.js"):
        r = c.get(path)
        assert r.status_code == 200 and len(r.text) > 100
    sw = c.get("/chat/sw.js")
    assert sw.headers.get("service-worker-allowed") == "/chat"
    assert "fetch" in sw.text
    # 배너 CSS 수정이 옛 캐시에 갇히지 않도록: 캐시 버전 올림 + CSS/JS 네트워크 우선
    assert "nas-ai-chat-v4" in sw.text
    assert "networkFirst" in sw.text and "/chat/style.css" in sw.text
    js = c.get("/chat/app.js")
    assert "reg.update()" in js.text


def test_chat_routes_registered_on_server():
    paths = {getattr(r, "path", "") for r in server.mcp._custom_starlette_routes}
    for p in ("/chat", "/chat/manifest.json", "/chat/icon.svg", "/api/chat/login", "/api/chat/me",
              "/api/chat/logout", "/api/chat/message", "/api/chat/history"):
        assert p in paths


# ---- 인증 ---------------------------------------------------------------------------

def test_chat_api_requires_login(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    assert c.get("/api/chat/me").status_code == 401
    assert c.get("/api/chat/history").status_code == 401
    r = c.post("/api/chat/message", json={"message": "안녕"})
    assert r.status_code == 401 and r.json()["ok"] is False
    assert c.delete("/api/chat/message").status_code == 401
    # 가짜 쿠키도 거절
    c.cookies.set(chat_web.COOKIE, "made-up-token")
    assert c.get("/api/chat/me").status_code == 401


def test_chat_login_failure_and_success_sets_httponly_cookie(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    bad = c.post("/api/chat/login", json={"username": "admin", "password": "nope"})
    assert bad.status_code == 401 and bad.json()["ok"] is False
    bad2 = c.post("/api/chat/login", json={"username": "없는사람", "password": "whatever1"})
    assert bad2.status_code == 401
    # 비JSON 본문은 415
    assert c.post("/api/chat/login", data={"username": "admin", "password": "pw-1234"}).status_code == 415

    ok = c.post("/api/chat/login", json=OWNER_LOGIN)
    assert ok.status_code == 200
    j = ok.json()
    assert j["ok"] is True and j["user"]["name"] == "owner" and j["user"]["role"] == "owner"
    sc = ok.headers["set-cookie"].lower()
    assert "chat_session=" in sc and "httponly" in sc and "samesite=lax" in sc and "path=/" in sc
    assert "adm-token-1234" not in ok.text and "pw-1234" not in ok.text

    me = c.get("/api/chat/me")
    assert me.status_code == 200 and me.json()["user"]["role"] == "owner"
    # 로그인 후에는 /chat 페이지가 채팅 화면으로 나온다
    page = c.get("/chat")
    assert 'data-logged-in="1"' in page.text and 'id="chat-form"' in page.text
    assert "로그아웃" in page.text and "홈 화면에 추가" in page.text

    c.post("/api/chat/logout")
    assert c.get("/api/chat/me").status_code == 401
    assert 'data-logged-in="0"' in c.get("/chat").text


def test_chat_login_with_tokens(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    # ADMIN_API_TOKEN → 주인
    r = c.post("/api/chat/login", json={"token": "adm-token-1234"})
    assert r.status_code == 200 and r.json()["user"]["role"] == "owner"
    assert "adm-token-1234" not in r.text
    c.post("/api/chat/logout")
    # 가족 접속 토큰 → 그 가족
    mom, _ = users.add("엄마", ["research"], password="haha1234")
    r = c.post("/api/chat/login", json={"token": mom.token})
    assert r.status_code == 200
    j = r.json()
    assert j["user"]["name"] == "엄마" and j["user"]["role"] == "user"
    assert mom.token not in r.text and "adm-token-1234" not in r.text
    # 틀린 토큰
    c.post("/api/chat/logout")
    assert c.post("/api/chat/login", json={"token": "wrong-token"}).status_code == 401


def test_chat_login_rate_limited(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    for _ in range(chat_web.LOGIN_FAIL_LIMIT):
        assert c.post("/api/chat/login", json={"username": "admin", "password": "bad"}).status_code == 401
    r = c.post("/api/chat/login", json=OWNER_LOGIN)
    assert r.status_code == 429


# ---- 가족 계정 권한 격리 -------------------------------------------------------------

def test_family_user_chats_with_own_perms_and_no_owner_leak(data_dir, setting, monkeypatch):
    _setup(setting, data_dir)
    mom, _ = users.add("엄마", ["research"], password="haha1234")
    calls = []
    _fake_chat(monkeypatch, calls=calls)
    c = _client()
    assert c.post("/api/chat/login", json=MOM_LOGIN).status_code == 200

    me = c.get("/api/chat/me").json()
    assert me["user"] == {"name": "엄마", "role": "user", "perms": ["research"], "is_owner": False}

    # 본문으로 주인·다른 세션을 흉내 내도 무시된다
    r = c.post("/api/chat/message", json={"message": "안녕", "user": "owner", "session_id": "web:owner",
                                          "role": "owner"})
    assert r.status_code == 200
    j = r.json()
    assert calls[0]["user"] == "엄마" and calls[0]["perms"] == ["research"]
    assert calls[0]["free_first"] is True and calls[0]["surface"] == "web"
    assert j["session_id"] == "web:엄마"
    assert j["user"]["role"] == "user"
    assert mom.token not in r.text and "adm-token-1234" not in r.text and "research" != j["user"]["role"]

    # 주인 세션 기록은 건드리지 않는다
    assert admin.chat_history("web:owner") == []
    assert len(admin.chat_history("web:엄마")) == 2


# ---- 메시지·초기화·기록 -------------------------------------------------------------

def test_chat_message_history_and_reset(data_dir, setting, monkeypatch):
    _setup(setting, data_dir)
    calls = []
    _fake_chat(monkeypatch, reply="오늘은 맑아요", tools=["naver_search"], calls=calls)
    c = _client()
    assert c.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200

    r = c.post("/api/chat/message", json={"message": "오늘 날씨 어때?"})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["reply"] == "오늘은 맑아요"
    assert j["model"] == "gemini-3-flash" and j["engine"] == "gemini"
    assert j["tools_used"] == ["naver_search"] and j["elapsed_ms"] == 12
    assert j["session_id"] == "web:owner" and j["user"]["role"] == "owner"
    assert calls[0]["user"] == "owner" and calls[0]["history"] == []

    # 두 번째 질문에는 앞 대화가 history 로 들어간다
    assert c.post("/api/chat/message", json={"message": "내일은?"}).status_code == 200
    assert [m["role"] for m in calls[1]["history"]] == ["user", "assistant"]
    assert calls[1]["history"][0]["content"] == "오늘 날씨 어때?"

    # /api/chat/history 로 화면 복원용 기록
    h = c.get("/api/chat/history").json()
    assert h["count"] == 4 and h["messages"][0]["text"] == "오늘 날씨 어때?"
    assert h["messages"][1]["role"] == "assistant" and h["messages"][1]["engine"] == "gemini"
    assert h["messages"][1]["text"] == "오늘은 맑아요"

    # reset: true → 세션만 지운다
    r = c.post("/api/chat/message", json={"message": "x", "reset": True})
    assert r.status_code == 200 and r.json()["reset"] is True and r.json()["cleared"] == 4
    assert admin.chat_history("web:owner") == [] and c.get("/api/chat/history").json()["count"] == 0

    # "/초기화" 명령
    assert c.post("/api/chat/message", json={"message": "질문"}).status_code == 200
    r = c.post("/api/chat/message", json={"message": "/초기화"})
    assert r.status_code == 200 and r.json()["reset"] is True and r.json()["cleared"] == 2

    # DELETE 로 초기화
    assert c.post("/api/chat/message", json={"message": "지울 질문"}).status_code == 200
    d = c.delete("/api/chat/message")
    assert d.status_code == 200 and d.json()["reset"] is True and d.json()["cleared"] == 2
    assert c.get("/api/chat/history").json()["count"] == 0


def test_chat_users_have_separate_sessions(data_dir, setting, monkeypatch):
    _setup(setting, data_dir)
    users.add("엄마", ["research", "memory"], password="haha1234")
    calls = []
    _fake_chat(monkeypatch, calls=calls)
    owner = _client()
    mom = _client()
    assert owner.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200
    assert mom.post("/api/chat/login", json=MOM_LOGIN).status_code == 200

    assert owner.post("/api/chat/message", json={"message": "주인 질문"}).status_code == 200
    assert mom.post("/api/chat/message", json={"message": "엄마 질문"}).status_code == 200
    assert calls[1]["user"] == "엄마" and calls[1]["history"] == []   # 주인 기록이 섞이지 않는다

    assert [m["text"] for m in owner.get("/api/chat/history").json()["messages"]] == ["주인 질문", "안녕하세요! 도와드릴게요."]
    assert [m["text"] for m in mom.get("/api/chat/history").json()["messages"]] == ["엄마 질문", "안녕하세요! 도와드릴게요."]
    # 엄마가 초기화해도 주인 기록은 남는다
    assert mom.delete("/api/chat/message").status_code == 200
    assert owner.get("/api/chat/history").json()["count"] == 2


def test_chat_message_validation_errors_and_busy(data_dir, setting, monkeypatch):
    _setup(setting, data_dir)
    _fake_chat(monkeypatch)
    c = _client()
    assert c.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200
    assert c.post("/api/chat/message", content=b"hi", headers={"Content-Type": "text/plain"}).status_code == 415
    r = c.post("/api/chat/message", headers={"Content-Type": "application/json"}, content=b"not json")
    assert r.status_code == 400
    assert c.post("/api/chat/message", json=[1, 2]).status_code == 400
    assert c.post("/api/chat/message", json={}).status_code == 400
    assert c.post("/api/chat/message", json={"message": "   "}).status_code == 400
    assert c.post("/api/chat/message", json={"message": 123}).status_code == 400
    assert c.post("/api/chat/message", json={"message": "안녕", "reset": "yes"}).status_code == 400
    r = c.post("/api/chat/message", json={"message": "가" * (admin.CHAT_MAX_CHARS + 1)})
    assert r.status_code == 400 and "길어요" in r.json()["message"]

    chat_web._busy.add("web:owner")
    try:
        r = c.post("/api/chat/message", json={"message": "안녕"})
        assert r.status_code == 409 and r.json()["error"] == "busy"
    finally:
        chat_web._busy.discard("web:owner")


def test_chat_agent_error_is_reported_and_not_logged(data_dir, setting, monkeypatch):
    _setup(setting, data_dir)
    _fake_chat(monkeypatch, error=agent.AgentError("무료 AI들이 지금 붐벼요"))
    c = _client()
    assert c.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200
    r = c.post("/api/chat/message", json={"message": "실패할 질문"})
    assert r.status_code == 502
    j = r.json()
    assert j["ok"] is False and j["error"] == "agent_error" and "붐벼요" in j["message"]
    assert admin.chat_history("web:owner") == []
    assert c.get("/api/chat/history").json()["count"] == 0


# ---- 세션 보안 (비밀번호 변경 시 로그인 끝, 저장된 해시는 쿠키로 못 씀) ----------------------

def test_chat_session_ends_when_owner_password_changes(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    assert c.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200
    assert c.get("/api/chat/me").status_code == 200
    setting(owner_password="new-pw-5678")
    assert c.get("/api/chat/me").status_code == 401


def test_chat_session_ends_when_family_password_changes(data_dir, setting):
    _setup(setting, data_dir)
    users.add("엄마", ["research"], password="haha1234")
    c = _client()
    assert c.post("/api/chat/login", json=MOM_LOGIN).status_code == 200
    assert c.get("/api/chat/me").status_code == 200
    users.update("엄마", new_password="newpass1234")
    assert c.get("/api/chat/me").status_code == 401


def test_stored_session_hash_is_not_a_valid_cookie(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    assert c.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200
    stored = next(iter(chat_web._sessions))
    c2 = _client()
    c2.cookies.set(chat_web.COOKIE, stored)
    assert c2.get("/api/chat/me").status_code == 401


def test_chat_dark_ui_layout(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    assert c.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200
    page = c.get("/chat").text
    # 상단: 이름·로그인 상태와 새 대화/알림/오늘
    assert "로그인됨" in page and 'class="dot-on"' in page
    for el in ('id="reset-btn"', 'id="alerts-btn"', 'id="today-btn"'):
        assert el in page
    assert "새 대화" in page and "오늘" in page
    # 하단 탭바와 설정 패널(로그아웃·홈 화면 추가 유지)
    for label in ("대화", "메모", "일정", "도움말", "설정"):
        assert label in page
    for el in ('id="tab-chat"', 'id="tab-memo"', 'id="tab-calendar"', 'id="help-btn"',
               'id="tab-settings"', 'id="settings-panel"', 'id="logout-btn"', 'id="install-btn"'):
        assert el in page
    assert 'placeholder="말씀하세요..."' in page
    css = c.get("/chat/style.css").text
    assert "--bg:#111114" in css and ".tabbar" in css
    js = c.get("/chat/app.js").text
    assert "오늘 일정 알려줘" in js and "내 메모 보여줘" in js
    # 알림: 접힌 상태 숫자 배지 + 벨 클릭 시 목록 패널 토글
    assert 'id="alerts-badge"' in page and 'id="alerts-panel"' in page
    assert ".alerts-badge" in css and ".alerts-panel" in css
    assert "/api/chat/alerts-count" in js and "/api/chat/alerts/read" in js and "99+" in js
    m = c.get("/chat/manifest.json").json()
    assert m["background_color"] == "#111114" and m["theme_color"] == "#111114"


def test_chat_alerts_badge_and_panel_api(data_dir, setting):
    _setup(setting, data_dir)
    c = _client()
    # 미로그인 401
    assert c.get("/api/chat/alerts-count").status_code == 401
    assert c.get("/api/chat/alerts").status_code == 401
    assert c.post("/api/chat/alerts/read").status_code == 401
    assert c.post("/api/chat/login", json=OWNER_LOGIN).status_code == 200
    assert c.get("/api/chat/alerts-count").json() == {"ok": True, "unread": 0}
    notify.inbox_add(users.OWNER, "첫 알림", "본문 하나")
    notify.inbox_add(users.OWNER, "둘째 알림", "본문 둘")
    notify.inbox_add("엄마", "남의 알림", "보이면 안 됨")
    assert c.get("/api/chat/alerts-count").json()["unread"] == 2
    j = c.get("/api/chat/alerts").json()
    assert j["ok"] and j["unread"] == 2
    titles = [a["title"] for a in j["alerts"]]
    assert titles == ["둘째 알림", "첫 알림"]  # 최신순, 남의 알림 제외
    assert all(a["time"] and not a["read"] for a in j["alerts"])
    # 목록 조회만으로는 읽음 처리 안 됨, read 호출 후 배지 0
    assert c.get("/api/chat/alerts-count").json()["unread"] == 2
    assert c.post("/api/chat/alerts/read").json() == {"ok": True, "unread": 0}
    assert c.get("/api/chat/alerts-count").json()["unread"] == 0
    assert all(a["read"] for a in c.get("/api/chat/alerts").json()["alerts"])
