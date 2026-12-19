import asyncio
import http.server
import threading
from functools import partial

from app import naver, research, urlguard, websearch

ARTICLE = "<html><head><meta charset='utf-8'><title>{t}</title></head><body><article><h1>{t}</h1>{body}</article></body></html>"
GOOD = "".join(f"<p>{i}번째 문단: 내돈내산 후기입니다. 흡입력이 좋고 소음이 적은 편이며, 단점은 문턱을 {i}cm 이상 잘 못 넘는다는 점입니다.</p>" for i in range(6))
AD = "".join(f"<p>{i}번째: 최고의 제품입니다. 디자인과 성능이 모두 완벽해서 꼭 사시길 추천드립니다.</p>" for i in range(5)) + "<p>업체로부터 제품을 무상으로 제공받아 작성했으며 소정의 원고료를 받았습니다.</p>"


def _serve(tmp_path):
    for i in range(4):
        (tmp_path / f"good{i}.html").write_text(ARTICLE.format(t=f"좋은글{i}", body=GOOD), encoding="utf-8")
    (tmp_path / "ad.html").write_text(ARTICLE.format(t="광고글", body=AD), encoding="utf-8")
    h = partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))

    def start():
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_port}"

    # 블로그 결과와 웹 결과가 서로 다른 도메인(포트)으로 보이게 서버를 하나 더 띄운다
    # (localhost 이름은 해석되지 않는 환경이 있어서 127.0.0.1 + 다른 포트를 쓴다)
    srv, base = start()
    srv2, alt = start()
    return srv, base, srv2, alt


def test_research_filters_sponsored(tmp_path, monkeypatch):
    srv, base, srv2, alt = _serve(tmp_path)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    # 테스트용 로컬 서버(127.0.0.1)는 SSRF 가드가 막으므로 이 테스트에서만 허용
    monkeypatch.setattr(urlguard, "host_blocked", lambda host: False)

    async def fake_naver(kind, q, n=10, sort="sim"):
        if kind == "blog":
            return [{"title": "광고글", "url": f"{base}/ad.html", "snippet": "", "source": "naver_blog"},
                    {"title": "좋은글0", "url": f"{base}/good0.html", "snippet": "", "source": "naver_blog"}]
        return []

    async def fake_web(q, n=10):
        return [{"title": f"좋은글{i}", "url": f"{alt}/good{i}.html", "snippet": "", "source": "web"} for i in (1, 2, 3)]

    monkeypatch.setattr(naver, "search", fake_naver)
    monkeypatch.setattr(websearch, "search", fake_web)
    try:
        r = asyncio.run(research.gather("로봇청소기", "general", 4))
    finally:
        srv.shutdown()
        srv2.shutdown()
    urls = [d["url"] for d in r["documents"]]
    assert len(urls) >= 2, r
    assert f"{base}/ad.html" not in urls
    assert r["sponsored_filtered"] == [f"{base}/ad.html"]
    md = research.to_markdown(r)
    assert "[1]" in md and "협찬 표기가 있어 제외한 글 1건" in md
