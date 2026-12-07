"""텍스트 정리, 광고성 글 판별 등 공용 유틸."""

from __future__ import annotations

import html
import re

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t ]+")

# 협찬/광고 표기 (공정위 추천·보증 심사지침 문구 포함)
SPONSORED_PATTERNS = [
    r"소정의\s*(원고료|수수료|금액)",
    r"(제품|서비스|상품|원고료|체험)[을를]?\s*(무상\s*)?(제공|지원)\s*받",
    r"업체(로부터|에서)\s*.{0,20}(제공|지원)",
    r"협찬\s*(을|를)?\s*받",
    r"#?\s*협찬",
    r"체험단",
    r"쿠팡\s*파트너스",
    r"(일정액의|일정)\s*수수료를\s*제공받",
    r"광고\s*포함",
    r"유료\s*광고",
    r"revu|레뷰|리뷰노트|강남맛집|디너의여왕|미블",
]
GENUINE_PATTERNS = [r"내\s*돈\s*내\s*산", r"직접\s*구매", r"광고\s*아님", r"협찬\s*(x|X|없음|아님)"]

_SP = [re.compile(p, re.I) for p in SPONSORED_PATTERNS]
_GE = [re.compile(p, re.I) for p in GENUINE_PATTERNS]


def strip_tags(s: str | None) -> str:
    if not s:
        return ""
    return html.unescape(_TAG.sub("", s)).strip()


def clean_text(s: str) -> str:
    lines = [_WS.sub(" ", ln).strip() for ln in s.splitlines()]
    out: list[str] = []
    for ln in lines:
        if not ln:
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(ln)
    return "\n".join(out).strip()


def sponsorship(text: str) -> dict:
    """협찬 표기 탐지. score>=2 면 협찬글로 본다."""
    hits = sorted({m.group(0).strip() for p in _SP for m in p.finditer(text)})
    genuine = sorted({m.group(0).strip() for p in _GE for m in p.finditer(text)})
    score = len(hits) * 2 - len(genuine)
    return {
        "sponsored": score >= 2,
        "signals": hits[:5],
        "genuine_signals": genuine[:3],
    }


def truncate(s: str, n: int) -> str:
    s = s.strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"
