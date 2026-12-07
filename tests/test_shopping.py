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
