from app import extract, naver, websearch
from app.text import sponsorship


def test_naver_blog_mobile_url():
    assert extract.naver_blog_mobile_url("https://blog.naver.com/abc_1/223456789012") == "https://m.blog.naver.com/abc_1/223456789012"
    assert (
        extract.naver_blog_mobile_url("https://blog.naver.com/PostView.naver?blogId=abc&logNo=223456789012")
        == "https://m.blog.naver.com/abc/223456789012"
    )
    assert extract.naver_blog_mobile_url("https://example.com/a/123456789") is None


def test_naver_blog_text():
    html = """<html><body><div class="se-title-text">제목입니다</div>
    <div class="se-main-container"><p class="se-text-paragraph">첫 문단</p><script>x()</script>
    <p class="se-text-paragraph">둘째 문단</p></div></body></html>"""
    title, text = extract._naver_blog_text(html)
    assert title == "제목입니다"
    assert "첫 문단" in text and "둘째 문단" in text and "x()" not in text


def test_parse_naver_search_blog():
    html = """<div><a href="https://blog.naver.com/user1/223000000001">로봇청소기 추천 후기</a>
    <a href="https://blog.naver.com/user1/223000000001">이 글은 로봇청소기를 1년간 쓰면서 느낀 장단점을 아주 자세하게 정리한 글입니다 정말로요</a>
    <a href="https://m.blog.naver.com/user2/223000000002">두번째 글 제목</a>
    <a href="https://blog.naver.com/user3">블로그 홈(제외)</a></div>"""
    items = naver.parse_search_html("blog", html, "https://search.naver.com/", 10)
    assert [i["url"] for i in items] == [
        "https://blog.naver.com/user1/223000000001",
        "https://blog.naver.com/user2/223000000002",
    ]
    assert items[0]["title"] == "로봇청소기 추천 후기"
    assert items[0]["snippet"].startswith("이 글은")


def test_parse_ddg():
    html = """<div class="result results_links"><a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fpage&rut=x">Example</a>
    <a class="result__snippet">snippet text</a></div>
    <div class="result result--ad"><a class="result__a" href="https://ad.example">Ad</a></div>"""
    res = websearch.parse_ddg(html, 10)
    assert res == [{"title": "Example", "url": "https://example.com/page", "snippet": "snippet text", "source": "web"}]


def test_sponsorship():
    assert sponsorship("본 포스팅은 업체로부터 제품을 무상으로 제공받아 작성되었으며 소정의 원고료를 받았습니다")["sponsored"]
    assert sponsorship("이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다")["sponsored"]
    r = sponsorship("내돈내산 솔직 후기입니다")
    assert not r["sponsored"] and r["genuine_signals"]
    assert not sponsorship("그냥 평범한 글")["sponsored"]


def test_explain_naver_api_error():
    import httpx

    from app import naver

    def err(code, body):
        req = httpx.Request("GET", "https://openapi.naver.com/v1/search/blog.json")
        return httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, json=body, request=req))

    assert "한도" in naver.explain_api_error(err(429, {"errorCode": "010", "errorMessage": "Rate limit"}))
    assert "권한" in naver.explain_api_error(err(403, {"errorCode": "SE99", "errorMessage": "no"}))
    assert "키가 틀렸" in naver.explain_api_error(err(401, {"errorCode": "024", "errorMessage": "auth"}))


def test_hub_route_and_shop_parse(setting):
    from app import naver

    setting(naver_hub_id="h", naver_hub_secret="s", naver_client_id="", naver_client_secret="")
    url, h = naver._api_route("blog")
    assert url == "https://naverapihub.apigw.ntruss.com/search/v1/blog" and h["X-NCP-APIGW-API-KEY-ID"] == "h"
    assert naver._api_route("shop") is None  # 쇼핑은 HUB에 없음
    setting(naver_client_id="c", naver_client_secret="d")
    assert naver._api_route("shop")[0].endswith("/v1/search/shop.json")
    assert "apihub" in naver._api_route("kin")[0]

    import json
    data = {"props": {"pageProps": {"list": [
        {"item": {"productTitle": "<b>로지텍</b> 무선 마우스 M650", "lowPrice": "39000", "mallName": "A몰",
                  "crUrl": "https://cr.shopping.naver.com/1", "nvMid": "111"}},
        {"item": {"productName": "무선 마우스 B", "price": 12900, "id": "222"}},
        {"item": {"title": "가격 없음 상품"}},
    ]}}}
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(data, ensure_ascii=False)}</script></html>'
    items = naver.parse_shop_html(html, 10)
    assert [(i["title"], i["price"]) for i in items] == [("로지텍 무선 마우스 M650", 39000), ("무선 마우스 B", 12900)]
    assert items[0]["mall"] == "A몰" and items[1]["url"].endswith("/catalog/222")


def test_hub_error_explain():
    import httpx

    from app import naver

    req = httpx.Request("GET", "https://x")
    e = httpx.HTTPStatusError("x", request=req, response=httpx.Response(
        401, json={"errorCode": "024", "errorMessage": "Scopes are Empty"}, request=req))
    assert "API HUB" in naver.explain_api_error(e)
    e = httpx.HTTPStatusError("x", request=req, response=httpx.Response(
        429, json={"error": {"errorCode": "400", "message": "Quota Exceeded"}}, request=req))
    assert "한도" in naver.explain_api_error(e)
