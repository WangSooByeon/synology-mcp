"""네이버 데이터랩 쇼핑인사이트: 분야별·키워드별·기기/성별/연령별 검색 클릭 추이.

개발자센터 앱의 NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 으로 호출한다.
(developers.naver.com → 내 애플리케이션 → API 설정에서 '데이터랩(쇼핑인사이트)'을 켜야 해요.)
스마트스토어 사입 상품 리서치용이라 숫자는 '기간 내 최고 = 100' 인 상대 지수(ratio)로 돌려준다.
"""

from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

import httpx

from .config import settings

log = logging.getLogger(__name__)

API = "https://openapi.naver.com/v1/datalab/shopping"

# 네이버쇼핑 1차 분야 코드 (cat_id)
CATEGORIES: dict[str, str] = {
    "패션의류": "50000000",
    "패션잡화": "50000001",
    "화장품/미용": "50000002",
    "디지털/가전": "50000003",
    "가구/인테리어": "50000004",
    "출산/육아": "50000005",
    "식품": "50000006",
    "스포츠/레저": "50000007",
    "생활/건강": "50000008",
    "여가/생활편의": "50000009",
    "면세점": "50000010",
    "도서": "50005542",
}
_CODE_NAME = {v: k for k, v in CATEGORIES.items()}
MODES = ("category", "keyword", "age", "gender", "device")
MODE_LABEL = {
    "category": "분야별 트렌드",
    "keyword": "키워드별 트렌드",
    "age": "연령별 추이",
    "gender": "성별 추이",
    "device": "기기별 추이",
}
_TIME_UNIT_KO = {"date": "일간", "week": "주간", "month": "월간"}
_AGES = ("10", "20", "30", "40", "50", "60")
_AGE_LABEL = {"10": "10대", "20": "20대", "30": "30대", "40": "40대", "50": "50대", "60": "60대+"}
_GENDER_LABEL = {"f": "여성", "m": "남성"}
_DEVICE_LABEL = {"pc": "PC", "mo": "모바일"}
_MIN_DATE = dt.date(2017, 8, 1)


class DatalabError(RuntimeError):
    pass


def configured() -> bool:
    return bool(settings.naver_client_id and settings.naver_client_secret)


def _today() -> dt.date:
    try:
        return dt.datetime.now(ZoneInfo(settings.timezone)).date()
    except Exception:  # noqa: BLE001
        return dt.datetime.now(ZoneInfo("Asia/Seoul")).date()


def resolve_category(value: str) -> tuple[str, str]:
    """'디지털/가전' 또는 '50000003' → (이름, 코드)."""
    v = str(value or "").strip()
    if not v:
        raise DatalabError("분야(category)가 필요해요. 예: 디지털/가전 (또는 코드 50000003)")
    if v in CATEGORIES:
        return v, CATEGORIES[v]
    if v in _CODE_NAME:
        return _CODE_NAME[v], v
    compact = v.replace(" ", "")
    for name, code in CATEGORIES.items():
        if compact == name.replace(" ", "") or compact == code:
            return name, code
    raise DatalabError(
        f"모르는 분야예요: {value}. 쓸 수 있는 분야: " + ", ".join(f"{n}({c})" for n, c in CATEGORIES.items())
    )


def parse_categories(values: str) -> list[tuple[str, str]]:
    parts = [p.strip() for p in str(values or "").split(",") if p.strip()]
    if not parts:
        raise DatalabError("비교할 분야를 하나 이상 주세요 (최대 3개, 쉼표로 구분).")
    if len(parts) > 3:
        raise DatalabError("분야는 한 번에 3개까지 비교할 수 있어요.")
    return [resolve_category(p) for p in parts]


def parse_keywords(values: str, limit: int = 5) -> list[str]:
    parts = [p.strip() for p in str(values or "").split(",") if p.strip()]
    if not parts:
        raise DatalabError("검색 키워드를 하나 이상 주세요 (쉼표로 구분).")
    if len(parts) > limit:
        raise DatalabError(f"키워드는 한 번에 {limit}개까지 비교할 수 있어요.")
    return parts


def parse_filters(device: str = "", gender: str = "", ages: str = "") -> dict:
    out: dict = {}
    d = str(device or "").strip().lower()
    if d:
        if d not in ("pc", "mo"):
            raise DatalabError("device 는 pc 또는 mo 만 가능해요.")
        out["device"] = d
    g = str(gender or "").strip().lower()
    if g:
        if g not in ("m", "f"):
            raise DatalabError("gender 는 m(남성) 또는 f(여성) 만 가능해요.")
        out["gender"] = g
    a = [x.strip().replace("대", "").replace("+", "") for x in str(ages or "").split(",") if x.strip()]
    if a:
        bad = [x for x in a if x not in _AGES]
        if bad:
            raise DatalabError("ages 는 10,20,30,40,50,60 중에서 쉼표로 주세요.")
        out["ages"] = a
    return out


def resolve_dates(start_date: str = "", end_date: str = "", time_unit: str = "week",
                  today: dt.date | None = None) -> tuple[str, str]:
    if time_unit not in ("date", "week", "month"):
        raise DatalabError("time_unit 은 date / week / month 중 하나예요.")
    today = today or _today()

    def parse(s: str, default: dt.date) -> dt.date:
        s = str(s or "").strip()
        if not s:
            return default
        if len(s) != 10 or s[4] != "-" or s[7] != "-":
            raise DatalabError(f"날짜는 YYYY-MM-DD 형식이어야 해요: {s}")
        try:
            return dt.date.fromisoformat(s)
        except ValueError as e:
            raise DatalabError(f"날짜는 YYYY-MM-DD 형식이어야 해요: {s}") from e

    end = parse(end_date, today)
    span = {"date": 30, "week": 84, "month": 365}[time_unit]
    start = parse(start_date, end - dt.timedelta(days=span))
    if start < _MIN_DATE:
        start = _MIN_DATE
    if start > end:
        raise DatalabError("start_date 가 end_date 보다 늦을 수 없어요.")
    return start.isoformat(), end.isoformat()


def build_request(mode: str, *, categories: str = "", category: str = "", keywords: str = "",
                  keyword: str = "", start_date: str = "", end_date: str = "",
                  time_unit: str = "week", device: str = "", gender: str = "", ages: str = "",
                  today: dt.date | None = None) -> tuple[str, dict, str]:
    """(API 경로, 요청 body, 사람이 읽을 대상 설명)을 만든다."""
    if mode not in MODES:
        raise DatalabError(f"mode 는 {', '.join(MODES)} 중 하나예요.")
    start, end = resolve_dates(start_date, end_date, time_unit, today=today)
    filters = parse_filters(device, gender, ages)
    body: dict = {"startDate": start, "endDate": end, "timeUnit": time_unit}
    target = ""

    if mode == "category":
        cats = parse_categories(categories)
        body["category"] = [{"name": name, "param": [code]} for name, code in cats]
        target = " vs ".join(name for name, _ in cats)
        path = "/categories"
    else:
        cat_name, cat_code = resolve_category(category)
        kws = [k.strip() for k in str(keywords or "").split(",") if k.strip()]
        single = str(keyword or "").strip() or (kws[0] if kws else "")
        if mode == "keyword":
            kws = parse_keywords(keywords or single, 5)
            body["category"] = cat_code
            body["keyword"] = [{"name": k, "param": [k]} for k in kws]
            target = f"{cat_name}: " + ", ".join(kws)
            path = "/category/keywords"
        else:
            if not single:
                # 키워드를 비우면 분야 전체의 연령/성별/기기별 추이
                path = f"/category/{mode}"
                body["category"] = cat_code
                target = f"{cat_name} 전체"
            else:
                if len(kws) > 1:
                    raise DatalabError(f"{MODE_LABEL[mode]}는 키워드를 한 번에 하나만 볼 수 있어요 (keyword={single}).")
                path = f"/category/keyword/{mode}"
                body["category"] = cat_code
                body["keyword"] = single
                target = f"{cat_name} / {single}"

    if filters:
        body.update(filters)
    return path, body, target


async def _post(path: str, body: dict) -> dict:
    if not configured():
        raise DatalabError(
            "NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 이 없어요. 네이버 개발자센터 앱에서 '데이터랩(쇼핑인사이트)'을 켠 키가 필요해요."
        )
    headers = {
        "X-Naver-Client-Id": settings.naver_client_id,
        "X-Naver-Client-Secret": settings.naver_client_secret,
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{API}{path}", headers=headers, json=body)
    if r.status_code >= 400:
        raise DatalabError(explain_error(r))
    try:
        return r.json()
    except ValueError as e:
        raise DatalabError("네이버 데이터랩 응답을 읽지 못했어요.") from e


def explain_error(r: httpx.Response) -> str:
    msg = ""
    try:
        j = r.json()
        msg = str(j.get("errorMessage") or (j.get("error") or {}).get("message") or j.get("message") or "")
    except ValueError:
        msg = r.text[:200]
    if r.status_code == 401:
        return ("네이버 키가 틀렸거나 이 앱에 '데이터랩(쇼핑인사이트)' API가 없어요. "
                "developers.naver.com → 내 애플리케이션 → API 설정에서 데이터랩(쇼핑인사이트)을 켜 주세요.")
    if r.status_code == 403:
        return f"이 앱에 데이터랩(쇼핑인사이트) 사용 권한이 없어요: {msg}"
    if r.status_code == 429:
        return "네이버 데이터랩 호출 한도를 넘었어요. 잠시(또는 자정) 뒤 다시 해 주세요."
    if r.status_code == 400:
        return f"요청이 올바르지 않아요: {msg}"
    return f"네이버 데이터랩 오류 {r.status_code}: {msg}"


async def query(mode: str, **kw) -> dict:
    path, body, target = build_request(mode, **kw)
    data = await _post(path, body)
    return {
        "mode": mode,
        "path": path,
        "body": body,
        "target": target,
        "start": body["startDate"],
        "end": body["endDate"],
        "time_unit": body["timeUnit"],
        "filters": {k: body[k] for k in ("device", "gender", "ages") if k in body},
        "results": data.get("results") or [],
    }


async def ping() -> str:
    """관리 API 연결 테스트용: 최근 7일 디지털/가전 분야 추이를 1건 조회."""
    today = _today()
    res = await query("category", categories="디지털/가전", start_date=(today - dt.timedelta(days=6)).isoformat(),
                      end_date=today.isoformat(), time_unit="date")
    n = len(res.get("results") or [])
    return f"분야별 추이 조회 성공 ({n}건)"


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _stats(points: list[tuple[str, float]]) -> dict:
    pts = [(p, r) for p, r in points if p]
    if not pts:
        return {}
    vals = [r for _, r in pts]
    peak = max(pts, key=lambda x: x[1])
    recent = pts[-1]
    base = pts[-5] if len(pts) >= 5 else pts[0]
    delta = recent[1] - base[1]
    return {
        "avg": sum(vals) / len(vals),
        "peak": peak[1],
        "peak_period": peak[0],
        "recent": recent[1],
        "recent_period": recent[0],
        "delta": delta,
        "pct": (delta / base[1] * 100) if base[1] else 0.0,
        "points": pts,
    }


def _short(period: str) -> str:
    return period[5:] if len(period) == 10 else period


def _flow(st: dict, n: int = 6) -> str:
    pts = st.get("points") or []
    shown = pts[-n:] if len(pts) > n else pts
    return " → ".join(f"{_short(p)} {r:.1f}" for p, r in shown)


def _line(name: str, st: dict, idx: int | None = None) -> list[str]:
    head = f"{idx}. **{name}**" if idx is not None else f"- **{name}**"
    arrow = "▲" if st["delta"] > 0.05 else ("▼" if st["delta"] < -0.05 else "→")
    sign = "+" if st["delta"] >= 0 else ""
    return [
        head,
        f"   - 평균 {st['avg']:.1f} · 최근 {st['recent']:.1f} ({_short(st['recent_period'])}) · "
        f"최고 {st['peak']:.0f} ({_short(st['peak_period'])}) · 최근 흐름 {arrow} {sign}{st['delta']:.1f} ({sign}{st['pct']:.0f}%)",
        f"   - 최근 {min(6, len(st['points']))}개: {_flow(st)}",
    ]


def fmt(res: dict) -> str:
    mode = res.get("mode", "")
    unit = _TIME_UNIT_KO.get(res.get("time_unit", ""), res.get("time_unit", ""))
    filters = res.get("filters") or {}
    fbits = []
    if filters.get("device"):
        fbits.append(_DEVICE_LABEL.get(filters["device"], filters["device"]))
    if filters.get("gender"):
        fbits.append(_GENDER_LABEL.get(filters["gender"], filters["gender"]))
    if filters.get("ages"):
        fbits.append("·".join(_AGE_LABEL.get(a, a) for a in filters["ages"]))
    head = (f"# 네이버 쇼핑인사이트: {MODE_LABEL.get(mode, mode)} — {res.get('target', '')}\n"
            f"{res.get('start', '')} ~ {res.get('end', '')} · {unit}"
            + (f" · 필터 {' / '.join(fbits)}" if fbits else ""))
    note = "_숫자는 네이버 통합검색 쇼핑 영역·네이버쇼핑 검색 클릭 추이를 기간 내 최고=100 으로 나타낸 상대 지수예요._"
    results = res.get("results") or []
    if not results:
        return head + "\n" + note + "\n\n결과 데이터가 없어요."
    lines = [head, note, ""]

    grouped = any(isinstance(d, dict) and d.get("group") for r in results for d in (r.get("data") or []))
    if grouped:
        for r in results:
            title = r.get("title") or res.get("target") or "결과"
            by_group: dict[str, list[tuple[str, float]]] = {}
            for d in r.get("data") or []:
                g = str(d.get("group") or "")
                by_group.setdefault(g, []).append((str(d.get("period") or ""), _num(d.get("ratio"))))
            order = {"10": 0, "20": 1, "30": 2, "40": 3, "50": 4, "60": 5, "f": 0, "m": 1, "pc": 0, "mo": 1}
            lines.append(f"## {title}")
            for g in sorted(by_group, key=lambda x: (order.get(x, 99), x)):
                label = (_AGE_LABEL.get(g) or _GENDER_LABEL.get(g) or _DEVICE_LABEL.get(g) or g or "전체")
                st = _stats(by_group[g])
                if st:
                    lines += _line(label, st)
            lines.append("")
    else:
        for i, r in enumerate(results, 1):
            pts = [(str(d.get("period") or ""), _num(d.get("ratio"))) for d in (r.get("data") or [])]
            st = _stats(pts)
            if not st:
                continue
            name = r.get("title") or (r.get("keyword") or [res.get("target", "")])[0]
            lines += _line(name, st, i)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
