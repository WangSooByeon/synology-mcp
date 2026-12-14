import asyncio

from app import pricewatch, shopping

DANAWA = """
<ul class="product_list">
 <li class="prod_item" id="productItem111">
  <div class="prod_info"><p class="prod_name"><a href="https://prod.danawa.com/info/?pcode=111&keyword=x">로지텍 MX Master 3S</a></p></div>
  <div class="prod_pricelist"><ul><li><p class="price_sect"><a href="https://prod.danawa.com/info/?pcode=111"><strong>119,000</strong>원</a></p></li></ul></div>
 </li>
 <li class="prod_item" id="productItem222">
  <p class="prod_name"><a href="https://prod.danawa.com/info/?pcode=222">로지텍 M650 무선 마우스</a></p>
  <p class="price_sect"><a href="https://prod.danawa.com/info/?pcode=222"><strong>32,900</strong>원</a></p>
 </li>
</ul>"""


def test_parse_danawa():
    items = shopping.parse_danawa(DANAWA)
    assert [(i["title"], i["price"], i["product_id"]) for i in items] == [
        ("로지텍 MX Master 3S", 119000, "danawa:111"), ("로지텍 M650 무선 마우스", 32900, "danawa:222")]


def test_parse_product_variants():
    ld = '<html><head><meta property="og:title" content="상품A"><script type="application/ld+json">' \
         '{"@type":"Product","offers":{"@type":"Offer","price":"45000","priceCurrency":"KRW"}}</script></head></html>'
    assert shopping.parse_product(ld, "https://www.11st.co.kr/p/1")["price"] == 45000
    meta = '<meta property="og:title" content="B"><meta property="product:price:amount" content="12,500">'
    assert shopping.parse_product(meta)["price"] == 12500
    dan = '<title>다나와</title><span class="lwst_prc"><em class="prc_c">88,000</em>원</span>'
    assert shopping.parse_product(dan)["price"] == 88000
    js = '<title>스토어</title><script>window.__S={"product":{"discountedSalePrice":19900}}</script>'
    assert shopping.parse_product(js)["price"] == 19900
    assert shopping.parse_product("<title>x</title>")["price"] is None


def test_search_falls_back_to_danawa(monkeypatch):
    from app import naver

    async def naver_fail(*a, **k):
        raise RuntimeError("막힘")

    async def fake_danawa(q, limit=20):
        return shopping.parse_danawa(DANAWA)

    monkeypatch.setattr(naver, "search", naver_fail)
    monkeypatch.setattr(shopping, "danawa_search", fake_danawa)
    items = asyncio.run(shopping.search("마우스"))
    assert items[0]["source"] == "danawa"


def test_url_watch(monkeypatch, data_dir, setting):
    prices = iter([50000, 45000])

    async def fake_price(url):
        return {"title": "상품X", "price": next(prices), "url": url, "mall": "11st.co.kr", "how": "json-ld"}

    monkeypatch.setattr(shopping, "product_price", fake_price)
    r = asyncio.run(pricewatch.add("https://www.11st.co.kr/products/1", user="owner"))
    assert r["price"] == 50000
    w = pricewatch.list_watches("owner")[0]
    assert pricewatch.is_url_watch(w)
    res = asyncio.run(pricewatch.check_one(w))
    assert res["price"] == 45000 and res["alert"]


def test_tavily_danawa_fallback(monkeypatch, setting):
    from app import naver, tavily

    setting(tavily_api_key="tvly-x")
    shopping._skip_until.clear()

    async def naver_fail(*a, **k):
        raise RuntimeError("네이버가 자동 접속을 막았을 수 있어요")

    async def danawa_fail(*a, **k):
        raise shopping.ShopError("다나와가 자동 접속을 막았어요.")

    async def fake_search(q, limit=10, domains=None, topic="general", source="web"):
        assert domains in (["danawa.com"], None)
        return [{"title": "로지텍 시그니처 M650 (정품) (그라파이트) : 다나와 가격비교",
                 "url": "https://prod.danawa.com/info?pcode=16221932",
                 "snippet": "로지텍 시그니처 M650 ; 최저45,740원 ; 멤버십 최대 혜택가 43,578원", "source": source}]

    monkeypatch.setattr(naver, "search", naver_fail)
    monkeypatch.setattr(shopping, "danawa_search", danawa_fail)
    monkeypatch.setattr(tavily, "search", fake_search)
    items = asyncio.run(shopping.search("로지텍 M650"))
    assert items[0]["price"] == 45740 and items[0]["product_id"] == "danawa:16221932"
    assert items[0]["title"] == "로지텍 시그니처 M650 (정품) (그라파이트)"
    # 막힌 곳은 다음엔 건너뜀
    assert shopping._skip("네이버 쇼핑") and shopping._skip("다나와")


def test_product_price_via_tavily_extract(monkeypatch, setting):
    from app import tavily

    setting(tavily_api_key="tvly-x")

    class FakeClient:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): ...
        async def get(self, url):
            import httpx
            return httpx.Response(403, text="Access Denied", request=httpx.Request("GET", url))

    async def fake_html(url, **k):
        return url, "<title>Access Denied</title>Access Denied"

    async def fake_extract(url):
        return "로지텍 시그니처 M650\n최저가 45,740원\n카드 혜택가 43,000원"

    monkeypatch.setattr(shopping.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(shopping.pool, "get_html", fake_html)
    monkeypatch.setattr(tavily, "extract", fake_extract)
    info = asyncio.run(shopping.product_price("https://prod.danawa.com/info/?pcode=1"))
    assert info["price"] == 45740 and info["how"] == "tavily"
