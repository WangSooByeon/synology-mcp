"""리서치: 여러 소스 검색 → 본문 수집 → 협찬/중복 걸러내기 → 출처 붙여 정리."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlparse

from . import extract, naver, shopping, websearch
from .config import settings
from .text import truncate

log = logging.getLogger(__name__)

# 본문을 읽어도 의미 없는 도메인 (로그인 필요, 동영상 등)
SKIP_DOMAINS = ("youtube.com", "youtu.be", "instagram.com", "facebook.com", "tiktok.com", "x.com", "twitter.com")


def _domain(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.").removeprefix("m.")


def _key(url: str) -> str:
    mob = extract.naver_blog_mobile_url(url)
    return (mob or url).split("#")[0].rstrip("/").lower()


async def _safe(coro, label: str, errors: list[str]):
    try:
        return await coro
    except Exception as e:  # noqa: BLE001
        log.warning("%s 실패: %s", label, e)
        errors.append(f"{label}: {e}")
        return []


async def gather(
    query: str,
    mode: str = "general",
    max_sources: int = 8,
    include_sponsored: bool = False,
) -> dict:
    from . import quota

    quota.check_and_count("research")  # 한도 초과 시 QuotaError (호출한 쪽에서 안내)
    errors: list[str] = []
    use_naver = settings.naver_search_enabled
    tasks = {"web": _safe(websearch.search(query, 10), "웹 검색", errors)}
    if use_naver:
        tasks["blog"] = _safe(naver.search("blog", query, 20), "네이버 블로그 검색", errors)
    if mode == "product":
        tasks["shop"] = _safe(shopping.search(query, 15), "쇼핑 가격 검색", errors)
        if use_naver:
            tasks["cafe"] = _safe(naver.search("cafe", query, 10), "네이버 카페 검색", errors)
    elif use_naver:
        tasks["news"] = _safe(naver.search("news", query, 5), "네이버 뉴스 검색", errors)
    else:
        tasks["news"] = _safe(websearch.search(f"{query} 뉴스", 5), "웹 뉴스 검색", errors)

    keys = list(tasks)
    results = dict(zip(keys, await asyncio.gather(*tasks.values())))

    # 본문 읽을 후보: 블로그와 웹을 번갈아 섞어 다양성 확보
    seen_keys: set[str] = set()
    per_domain: dict[str, int] = {}
    candidates: list[dict] = []
    blog, web = results.get("blog", []), results.get("web", [])
    mixed: list[dict] = []
    for i in range(max(len(blog), len(web))):
        if i < len(blog):
            mixed.append(blog[i])
        if i < len(web):
            mixed.append(web[i])
    for item in mixed:
        url = item.get("url", "")
        d = _domain(url)
        if not url or any(d.endswith(s) for s in SKIP_DOMAINS):
            continue
        k = _key(url)
        if k in seen_keys:
            continue
        # 같은 블로거/사이트 글이 몰리지 않게 (네이버 블로그는 블로거 단위)
        owner = d
        if d.endswith("blog.naver.com"):
            parts = urlparse(url).path.strip("/").split("/")
            owner = f"blog:{parts[0] if parts else ''}"
        if per_domain.get(owner, 0) >= (1 if owner.startswith("blog:") else 2):
            continue
        per_domain[owner] = per_domain.get(owner, 0) + 1
        seen_keys.add(k)
        candidates.append(item)
    # 협찬글을 걸러낼 것을 감안해 넉넉히 읽는다
    to_read = candidates[: max_sources * 2]

    async def _read(item: dict):
        try:
            page = await extract.read(item["url"], max_chars=3500)
            return item, page
        except Exception as e:  # noqa: BLE001
            log.info("본문 읽기 실패 %s: %s", item["url"], e)
            return item, None

    pages = await asyncio.gather(*(_read(it) for it in to_read))

    docs, sponsored = [], []
    for item, page in pages:
        if not page or page["length"] < 150:
            continue
        doc = {
            "title": page["title"] or item.get("title", ""),
            "url": item["url"],
            "source": item.get("source", ""),
            "date": item.get("date") or page.get("date", ""),
            "author": item.get("author", ""),
            "sponsored": page["sponsored"],
            "signals": page["signals"],
            "genuine_signals": page["genuine_signals"],
            "text": page["text"],
        }
        (sponsored if doc["sponsored"] else docs).append(doc)

    if include_sponsored or len(docs) < max(2, max_sources // 3):
        # 비협찬 글이 너무 적으면 협찬글도 표시해서 넣는다
        docs += sponsored
    docs = docs[:max_sources]

    return {
        "query": query,
        "mode": mode,
        "documents": docs,
        "sponsored_filtered": [d["url"] for d in sponsored if d not in docs],
        "shopping": results.get("shop", []),
        "cafe": results.get("cafe", []),
        "news": results.get("news", []),
        "errors": errors,
    }


def _fmt_price(p) -> str:
    return f"{p:,}원" if isinstance(p, int) else "-"


def to_markdown(r: dict) -> str:
    out = [f"# 리서치 자료: {r['query']}", ""]
    out.append(
        "> 답변 작성 가이드: 아래 자료만 근거로 답하고, 문장마다 [번호]로 출처를 다세요. "
        "여러 글에서 공통으로 나오는 장단점을 우선하고, 의견이 갈리면 양쪽을 다 보여주세요. "
        "⚠️협찬 표시된 글은 신뢰도를 낮게 보세요. 마지막에 출처 목록(제목+링크)을 붙이세요."
    )
    out.append("")
    if r["shopping"]:
        out += ["## 네이버 쇼핑 가격", "", "| 상품 | 최저가 | 판매처 | 브랜드 |", "|---|---|---|---|"]
        for s in r["shopping"][:10]:
            out.append(
                f"| [{truncate(s['title'], 50)}]({s['url']}) | {_fmt_price(s.get('price'))} | "
                f"{s.get('mall', '')} | {s.get('brand') or s.get('maker', '')} |"
            )
        out.append("")
    out.append(f"## 본문 자료 ({len(r['documents'])}건)")
    for i, d in enumerate(r["documents"], 1):
        flag = " ⚠️협찬" if d["sponsored"] else (" ✅내돈내산" if d["genuine_signals"] else "")
        meta = " · ".join(x for x in (d["source"], d["author"], d["date"]) if x)
        out += ["", f"### [{i}] {d['title']}{flag}", f"{d['url']}  ", f"_{meta}_", ""]
        if d["sponsored"]:
            out.append(f"(협찬 표기: {', '.join(d['signals'])})")
        out.append(d["text"])
    if r["cafe"]:
        out += ["", "## 네이버 카페 글 (요약만, 본문은 로그인 필요)"]
        for c in r["cafe"][:8]:
            out.append(f"- [{c['title']}]({c['url']}) — {truncate(c['snippet'], 150)}")
    if r["news"]:
        out += ["", "## 관련 뉴스"]
        for n in r["news"][:5]:
            out.append(f"- [{n['title']}]({n['url']}) — {truncate(n['snippet'], 150)}")
    if r["sponsored_filtered"]:
        out += ["", f"_협찬 표기가 있어 제외한 글 {len(r['sponsored_filtered'])}건_"]
    if r["errors"]:
        out += ["", "_일부 검색 실패: " + "; ".join(r["errors"]) + "_"]
    return "\n".join(out)
