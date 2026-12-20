"""재배포 없이 API 키·설정 바꾸기 (DATA_DIR/runtime_config.json).

관리 HTTP API(POST /api/admin/config)가 여기에 저장하고, 저장하는 즉시 settings 에 반영한다.
컨테이너를 다시 빌드하지 않아도 다음 호출부터 새 키·설정이 쓰인다.
비밀 값은 절대 평문으로 돌려주지 않고 마지막 4자리만 보여 준다(describe()).
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

from . import statefile
from .config import settings

log = logging.getLogger(__name__)

# settings 속성 → (환경변수 이름, 비밀 여부, 기본값, 설명)
FIELDS: dict[str, tuple[str, bool, Any, str]] = {
    "gemini_api_key": ("GEMINI_API_KEY", True, "", "Google Gemini API 키"),
    "gemini_model": ("GEMINI_MODEL", False, "auto", "Gemini 모델 (auto / pro / 모델 이름)"),
    "groq_api_key": ("GROQ_API_KEY", True, "", "Groq API 키 (무료)"),
    "groq_model": ("GROQ_MODEL", False, "openai/gpt-oss-120b", "Groq 모델 이름"),
    "openrouter_api_key": ("OPENROUTER_API_KEY", True, "", "OpenRouter API 키"),
    "openrouter_model": ("OPENROUTER_MODEL", False, "free", "OpenRouter 모델 (free = 무료 자동)"),
    "naver_client_id": ("NAVER_CLIENT_ID", True, "", "네이버 개발자센터 Client ID"),
    "naver_client_secret": ("NAVER_CLIENT_SECRET", True, "", "네이버 개발자센터 Client Secret"),
    "naver_hub_id": ("NAVER_HUB_CLIENT_ID", True, "", "네이버 API HUB Client ID"),
    "naver_hub_secret": ("NAVER_HUB_CLIENT_SECRET", True, "", "네이버 API HUB Client Secret"),
    "kakao_rest_key": ("KAKAO_REST_KEY", True, "", "카카오 REST API 키"),
    "kakao_client_secret": ("KAKAO_CLIENT_SECRET", True, "", "카카오 Client Secret (카톡 알림)"),
    "tavily_api_key": ("TAVILY_API_KEY", True, "", "Tavily 웹 검색 API 키"),
    "dsm_url": ("DSM_URL", False, "", "DSM 주소 (예: http://192.168.0.10:5000)"),
    "dsm_user": ("DSM_USER", False, "", "DSM 상태 조회 계정"),
    "dsm_password": ("DSM_PASSWORD", True, "", "DSM 상태 조회 비밀번호"),
    "dsm_verify_ssl": ("DSM_VERIFY_SSL", False, False, "DSM TLS 인증서 검증 (true/false)"),
    "traccar_url": ("TRACCAR_URL", False, "", "Traccar 주소 (예: http://traccar:8082)"),
    "traccar_user": ("TRACCAR_USER", False, "", "Traccar 계정"),
    "traccar_password": ("TRACCAR_PASSWORD", True, "", "Traccar 비밀번호"),
    "traccar_token": ("TRACCAR_TOKEN", True, "", "Traccar 토큰"),
    "caldav_url": ("CALDAV_URL", False, "", "CalDAV 캘린더 컬렉션 주소"),
    "caldav_user": ("CALDAV_USER", False, "", "CalDAV 계정"),
    "caldav_password": ("CALDAV_PASSWORD", True, "", "CalDAV 비밀번호"),
}

_lock = threading.Lock()
_current: dict[str, Any] = {}
_loaded = False
_listeners: list[Callable[[], None]] = []


def _env_value(attr: str) -> Any:
    """환경변수(없으면 기본값)에서 원래 값을 읽는다. 저장 파일이 없을 때·되돌릴 때 쓴다."""
    env, _secret, default, _label = FIELDS[attr]
    raw = os.environ.get(env)
    if isinstance(default, bool):
        if raw is None:
            return default
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if raw is None:
        return default
    return raw.strip() if isinstance(default, str) else raw


def _file() -> Path:
    p = Path(settings.data_dir)
    try:
        p.mkdir(parents=True, exist_ok=True)
        (p / ".w").touch()
    except OSError:
        p = Path("/tmp/naver-mcp")
        p.mkdir(parents=True, exist_ok=True)
    return p / "runtime_config.json"


def path() -> Path:
    return _file()


def mask(value: Any) -> str:
    """비밀 값은 마지막 4자리만 보여 준다. 짧은 값은 아예 가린다."""
    s = "" if value is None else str(value)
    if not s:
        return ""
    if len(s) <= 8:
        return "••••"
    return "••••" + s[-4:]


def _coerce(attr: str, value: Any) -> Any:
    _env, _secret, default, _label = FIELDS[attr]
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            v = value.strip().lower()
            if v in ("1", "true", "yes", "on"):
                return True
            if v in ("0", "false", "no", "off"):
                return False
        raise ValueError(f"{attr} 은 true 또는 false 여야 해요.")
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        raise ValueError(f"{attr} 은 문자열이어야 해요.")
    s = str(value).strip()
    if len(s) > 4000:
        raise ValueError(f"{attr} 값이 너무 길어요.")
    if attr in ("dsm_url", "traccar_url", "caldav_url") and s and not s.startswith(("http://", "https://")):
        raise ValueError(f"{attr} 은 http:// 또는 https:// 로 시작해야 해요.")
    return s


def _apply_attr(attr: str, value: Any) -> None:
    """frozen dataclass 인 settings 를 즉시 바꾼다 (다른 모듈은 settings.xxx 를 호출 시점에 읽음)."""
    object.__setattr__(settings, attr, value)


def _save() -> None:
    # 비밀 키가 들어 있으므로 0o600 + 원자적 교체 + .bak (손상 파일은 덮어쓰지 않음)
    statefile.save_json(_file(), dict(_current), secret=True)


def normalize_key(key: str) -> str:
    k = str(key).strip()
    if k in FIELDS:
        return k
    up = k.upper()
    for attr, (env, *_rest) in FIELDS.items():
        if up == env or up == attr.upper():
            return attr
    raise ValueError(f"바꿀 수 없는 설정이에요: {key} (가능: {', '.join(FIELDS)})")


def _notify() -> None:
    for fn in list(_listeners):
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log.warning("런타임 설정 반영 콜백 실패: %s", e)


def add_listener(fn: Callable[[], None]) -> None:
    if fn not in _listeners:
        _listeners.append(fn)


def load() -> dict[str, Any]:
    """저장해 둔 런타임 설정을 읽어 settings 에 반영한다. 파일이 없으면 아무것도 안 한다.

    파일이 손상됐으면 StateCorruptError 를 낸다 — 빈 설정으로 시작해 다음 저장에서
    저장된 API 키를 지워 버리는 것보다, 멈추고 .bak 로 복구하게 하는 쪽이 안전하다.
    """
    global _loaded
    with _lock:
        # 손상 시 예외가 나도 기존 _current 를 비우지 않게 먼저 읽는다
        raw = statefile.load_json(_file(), dict, expect=dict, secret=True)
        _current.clear()
        if isinstance(raw, dict):
            for key, value in raw.items():
                try:
                    attr = normalize_key(key)
                    _current[attr] = _coerce(attr, value)
                except ValueError as e:
                    log.warning("런타임 설정 무시: %s", e)
        for attr, value in _current.items():
            _apply_attr(attr, value)
        _loaded = True
        data = dict(_current)
    _notify()
    return data


def _ensure_loaded() -> None:
    if not _loaded:
        load()


def apply(values: dict[str, Any], persist: bool = True) -> dict[str, Any]:
    """설정을 바꿔 바로 반영한다. 값이 빈 문자열·None 이면 그 항목은 환경변수 값으로 되돌린다."""
    if not isinstance(values, dict):
        raise ValueError("설정은 JSON 객체({...})로 보내 주세요.")
    _ensure_loaded()
    errors: list[str] = []
    normalized: dict[str, Any] = {}
    for key, value in values.items():
        try:
            attr = normalize_key(key)
            normalized[attr] = value
        except ValueError as e:
            errors.append(str(e))
    if errors:
        raise ValueError("; ".join(errors))
    with _lock:
        for attr, value in normalized.items():
            if value is None or (isinstance(value, str) and not value.strip()):
                _current.pop(attr, None)
                _apply_attr(attr, _env_value(attr))
                continue
            coerced = _coerce(attr, value)
            _current[attr] = coerced
            _apply_attr(attr, coerced)
        if persist:
            _save()
        data = dict(_current)
    _notify()
    return data


def describe() -> dict[str, dict]:
    """현재 설정 상태. 비밀 값은 마스킹해서만 돌려준다 (평문 절대 금지)."""
    _ensure_loaded()
    out: dict[str, dict] = {}
    for attr, (env, secret, default, label) in FIELDS.items():
        val = getattr(settings, attr)
        if attr in _current:
            source = "runtime"
        elif os.environ.get(env, "").strip():
            source = "env"
        elif isinstance(default, bool) or default:
            source = "default"
        else:
            source = "none"
        is_bool = isinstance(default, bool)
        out[attr] = {
            "key": attr,
            "env": env,
            "label": label,
            "type": "bool" if is_bool else "string",
            "secret": bool(secret),
            "configured": bool(val) if not is_bool else True,
            "source": source,
            "value": (mask(val) if secret else val) if not is_bool else bool(val),
        }
    return out


def services() -> dict[str, dict]:
    """대시보드가 쓰기 쉬운 '서비스별 연결 상태' 요약. 비밀 값은 여기서도 마스킹된다."""
    d = describe()

    def entry(attrs: list[str], configured: bool) -> dict:
        return {
            "configured": configured,
            "fields": {
                a: {"configured": d[a]["configured"], "value": d[a]["value"], "source": d[a]["source"]}
                for a in attrs
            },
        }

    return {
        "gemini": entry(["gemini_api_key", "gemini_model"], bool(settings.gemini_api_key)),
        "groq": entry(["groq_api_key", "groq_model"], bool(settings.groq_api_key)),
        "openrouter": entry(["openrouter_api_key", "openrouter_model"], bool(settings.openrouter_api_key)),
        "naver_search": entry(
            ["naver_client_id", "naver_client_secret", "naver_hub_id", "naver_hub_secret"], settings.has_naver_api
        ),
        "naver_datalab": entry(
            ["naver_client_id", "naver_client_secret"], bool(settings.naver_client_id and settings.naver_client_secret)
        ),
        "kakao": entry(["kakao_rest_key", "kakao_client_secret"], bool(settings.kakao_rest_key)),
        "tavily": entry(["tavily_api_key"], bool(settings.tavily_api_key)),
        "dsm": entry(
            ["dsm_url", "dsm_user", "dsm_password", "dsm_verify_ssl"],
            bool(settings.dsm_url and settings.dsm_user and settings.dsm_password),
        ),
        "traccar": entry(
            ["traccar_url", "traccar_token", "traccar_user", "traccar_password"],
            bool(settings.traccar_url and (settings.traccar_token or settings.traccar_user)),
        ),
    }


def reset_for_tests() -> None:
    """테스트용: 저장 파일을 무시하고 settings 를 환경변수 값으로 되돌린다."""
    global _loaded
    with _lock:
        _current.clear()
        for attr in FIELDS:
            _apply_attr(attr, _env_value(attr))
        _loaded = False
    _notify()
