"""환경 변수 설정."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default) or 0)
    except ValueError:
        return default


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class Settings:
    # MCP 접속 비밀 키. 설정하면 /mcp/<키> 경로 또는 Authorization: Bearer <키> 로만 접속 가능.
    auth_token: str = field(default_factory=lambda: os.environ.get("MCP_AUTH_TOKEN", "").strip())
    # 주인 로그인 (OAuth 로그인 화면용)
    owner_id: str = field(default_factory=lambda: os.environ.get("OWNER_ID", "admin").strip())
    owner_password: str = field(default_factory=lambda: os.environ.get("OWNER_PASSWORD", ""))
    # 사용자에게 알려줄 외부 주소 (예: https://<내이름>.synology.me:8443)
    public_url: str = field(default_factory=lambda: os.environ.get("PUBLIC_URL", "").strip().rstrip("/"))
    host: str = field(default_factory=lambda: os.environ.get("MCP_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _int("MCP_PORT", 8000))
    transport: str = field(default_factory=lambda: os.environ.get("MCP_TRANSPORT", "http"))
    # 인증 수단이 없을 때 HTTP 기동을 거부한다. 로컬 테스트 등에서만 ALLOW_NO_AUTH=1 로 허용.
    allow_no_auth: bool = field(default_factory=lambda: _bool("ALLOW_NO_AUTH"))
    # X-Forwarded-For 를 믿을 역방향 프록시의 IP/CIDR (쉼표 구분, 예: "127.0.0.1,172.17.0.0/16").
    # 비워 두면 프록시 헤더를 전혀 신뢰하지 않는다.
    trusted_proxies: str = field(default_factory=lambda: os.environ.get("TRUSTED_PROXIES", "").strip())

    # 네이버 검색 API (https://developers.naver.com 에서 무료 발급). 없으면 브라우저로 검색 화면을 읽음.
    naver_client_id: str = field(default_factory=lambda: os.environ.get("NAVER_CLIENT_ID", "").strip())
    naver_client_secret: str = field(default_factory=lambda: os.environ.get("NAVER_CLIENT_SECRET", "").strip())
    # 네이버 API HUB (2026-07부터 새 검색 키는 여기서 발급, 네이버클라우드 콘솔)
    naver_hub_id: str = field(default_factory=lambda: os.environ.get("NAVER_HUB_CLIENT_ID", "").strip())
    naver_hub_secret: str = field(default_factory=lambda: os.environ.get("NAVER_HUB_CLIENT_SECRET", "").strip())

    # 동시에 여는 브라우저 탭 수 (DS918+ 기준 4 권장)
    max_pages: int = field(default_factory=lambda: _int("MAX_BROWSER_PAGES", 4))
    # 비워두면 Playwright 내장 Chromium 사용
    browser_path: str = field(default_factory=lambda: os.environ.get("BROWSER_PATH", "").strip())
    page_timeout_ms: int = field(default_factory=lambda: _int("PAGE_TIMEOUT_MS", 20000))
    user_agent: str = field(
        default_factory=lambda: os.environ.get(
            "USER_AGENT",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36",
        )
    )

    # ---- 2단계: 네이버 블로그 댓글 (기본 꺼짐) ----
    enable_comments: bool = field(
        default_factory=lambda: os.environ.get("ENABLE_COMMENTS", "false").lower() in ("1", "true", "yes")
    )
    # 브라우저에서 복사한 네이버 로그인 쿠키: "NID_AUT=...; NID_SES=..."
    naver_cookies: str = field(default_factory=lambda: os.environ.get("NAVER_COOKIES", "").strip())
    comment_daily_limit: int = field(default_factory=lambda: _int("COMMENT_DAILY_LIMIT", 10))
    comment_min_interval_sec: int = field(default_factory=lambda: _int("COMMENT_MIN_INTERVAL_SEC", 120))
    data_dir: str = field(default_factory=lambda: os.environ.get("DATA_DIR", "/data"))

    # ---- 알림 (최저가 추적) ----
    telegram_bot_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", "").strip())
    ntfy_url: str = field(default_factory=lambda: os.environ.get("NTFY_URL", "").strip())
    price_check_hours: int = field(default_factory=lambda: _int("PRICE_CHECK_HOURS", 6))

    # ---- NAS 파일 (컨테이너에 연결한 폴더) ----
    nas_root: str = field(default_factory=lambda: os.environ.get("NAS_ROOT", "/nas"))
    nas_save_dir: str = field(default_factory=lambda: os.environ.get("NAS_SAVE_DIR", "/nas/MCP"))

    # ---- 사진 정리 (읽기/쓰기로 연결한 사진 폴더) ----
    photo_root: str = field(default_factory=lambda: os.environ.get("PHOTO_ROOT", "/photos"))

    # ---- 위치 기록 (Traccar) ----
    traccar_url: str = field(default_factory=lambda: os.environ.get("TRACCAR_URL", "").strip().rstrip("/"))
    traccar_user: str = field(default_factory=lambda: os.environ.get("TRACCAR_USER", "").strip())
    traccar_password: str = field(default_factory=lambda: os.environ.get("TRACCAR_PASSWORD", ""))
    traccar_token: str = field(default_factory=lambda: os.environ.get("TRACCAR_TOKEN", "").strip())
    # 좌표 → 장소 이름 (국내). https://developers.kakao.com 에서 REST API 키 (무료)
    kakao_rest_key: str = field(default_factory=lambda: os.environ.get("KAKAO_REST_KEY", "").strip())
    # 카톡 알림(카카오 로그인)용. 카카오 앱 REST API 키의 Client Secret 을 켜 두었으면 넣기
    kakao_client_secret: str = field(default_factory=lambda: os.environ.get("KAKAO_CLIENT_SECRET", "").strip())
    # ---- Tavily 웹 검색 (선택) ---- https://app.tavily.com
    tavily_api_key: str = field(default_factory=lambda: os.environ.get("TAVILY_API_KEY", "").strip())
    # ---- OpenRouter (선택) ---- https://openrouter.ai/keys
    openrouter_api_key: str = field(default_factory=lambda: os.environ.get("OPENROUTER_API_KEY", "").strip())
    # free = 무료 모델 자동 선택, 또는 모델 이름 (예: deepseek/deepseek-chat-v3.1:free)
    openrouter_model: str = field(default_factory=lambda: os.environ.get("OPENROUTER_MODEL", "free").strip())
    # ---- Gemini (두 번째 의견) ---- https://aistudio.google.com/apikey
    gemini_api_key: str = field(default_factory=lambda: os.environ.get("GEMINI_API_KEY", "").strip())
    # ---- Groq (선택, 무료) ---- https://console.groq.com/keys
    # 네이버 검색(API·화면 검색) 사용 여부. 기본 꺼짐: 키가 안 돼서 매번 브라우저로 돌아가며 느려졌음.
    # 끄면 검색은 웹 검색(Tavily → 다음 → DuckDuckGo)으로, 쇼핑은 다나와로 한다. 네이버 로그인 쿠키 기능은 그대로.
    naver_search_enabled: bool = field(default_factory=lambda: _bool("NAVER_SEARCH"))
    groq_api_key: str = field(default_factory=lambda: os.environ.get("GROQ_API_KEY", "").strip())
    # llama-3.3-70b-versatile 은 2026-08-16 종료됨. Groq 공식 권장 대체 모델이 기본값
    groq_model: str = field(default_factory=lambda: os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip())
    # auto = 그때그때 최신 무료·빠른 모델(Gemini Helium → Hydrogen → Flash), pro = 가장 똑똑한 모델(Gemini Carbon), 또는 모델 이름 직접
    gemini_model: str = field(default_factory=lambda: os.environ.get("GEMINI_MODEL", "auto").strip())
    # ---- 카카오톡 채널 챗봇 (카카오 i 오픈빌더 스킬 서버) ----
    # 스킬 주소 비밀 조각: PUBLIC_URL/kakao/skill/<이 값>. 비워 두면 챗봇이 꺼져 있어요.
    kakao_skill_secret: str = field(default_factory=lambda: os.environ.get("KAKAO_SKILL_SECRET", "").strip())
    # 한 사람이 하루에 보낼 수 있는 챗봇 메시지 수
    kakao_daily_limit: int = field(default_factory=lambda: _int("KAKAO_DAILY_LIMIT", 100))
    # ---- Claude (Anthropic API, 카톡 챗봇에서 주인/허용된 사람만) ---- https://platform.claude.com
    anthropic_api_key: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY", "").strip())
    anthropic_model: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5").strip())
    # low / medium / high: 높을수록 꼼꼼하지만 비쌈
    anthropic_effort: str = field(default_factory=lambda: os.environ.get("ANTHROPIC_EFFORT", "low").strip())
    # 한 달 Claude 사용 추정 금액(달러) 한도. 넘으면 그달은 무료 모델로 답함. 0이면 한도 없음
    claude_monthly_usd: float = field(default_factory=lambda: _float("CLAUDE_MONTHLY_USD", 5.0))
    timezone: str = field(default_factory=lambda: os.environ.get("TZ", "Asia/Seoul"))

    # ---- NAS 상태 (DSM API) ----
    dsm_url: str = field(default_factory=lambda: os.environ.get("DSM_URL", "").strip().rstrip("/"))
    dsm_user: str = field(default_factory=lambda: os.environ.get("DSM_USER", "").strip())
    dsm_password: str = field(default_factory=lambda: os.environ.get("DSM_PASSWORD", ""))
    dsm_verify_ssl: bool = field(
        default_factory=lambda: os.environ.get("DSM_VERIFY_SSL", "false").lower() in ("1", "true", "yes")
    )
    # DSM 인증서의 SHA-256 지문(선택). 자체 서명 인증서를 쓸 때 이 지문과 맞는지만 확인하는 용도.
    dsm_cert_fingerprint: str = field(
        default_factory=lambda: os.environ.get("DSM_CERT_FINGERPRINT", "").strip()
    )

    # ---- 관리 HTTP API (/api/admin/...): 피클 미니앱 대시보드용 ----
    # 비워 두면 관리 API가 꺼져요 (503). Authorization: Bearer <이 값> 으로만 호출할 수 있어요.
    admin_api_token: str = field(default_factory=lambda: os.environ.get("ADMIN_API_TOKEN", "").strip())
    # 피클 미니앱처럼 다른 주소에서 브라우저로 부를 때 허용할 Origin. 쉼표로 여러 개.
    # 기본값은 비어 있음(CORS 허용 안 함). 필요할 때만 명시적으로 넣고, "*"는 전부 허용이라 비권장.
    admin_cors_origins: str = field(default_factory=lambda: os.environ.get("ADMIN_CORS_ORIGINS", "").strip())

    # ---- 캘린더 (CalDAV, 선택) ----
    # 시놀로지 캘린더/Nextcloud 등 CalDAV 캘린더 컬렉션 주소. 비워 두면 캘린더 도구가 숨겨져요.
    caldav_url: str = field(default_factory=lambda: os.environ.get("CALDAV_URL", "").strip())
    caldav_user: str = field(default_factory=lambda: os.environ.get("CALDAV_USER", "").strip())
    caldav_password: str = field(default_factory=lambda: os.environ.get("CALDAV_PASSWORD", "").strip())

    @property
    def oauth_configured(self) -> bool:
        """OAuth 로그인(OWNER_PASSWORD + PUBLIC_URL)이 켜지는 조건."""
        return bool(self.public_url and self.owner_password)

    @property
    def has_http_auth(self) -> bool:
        """HTTP 모드에서 쓸 수 있는 인증 수단이 하나라도 있는지."""
        return self.oauth_configured or bool(self.auth_token)

    @property
    def has_naver_api(self) -> bool:
        return self.naver_search_enabled and (self.has_naver_hub or self.has_naver_devcenter)

    @property
    def has_naver_hub(self) -> bool:
        return bool(self.naver_hub_id and self.naver_hub_secret)

    @property
    def has_naver_devcenter(self) -> bool:
        return bool(self.naver_client_id and self.naver_client_secret)


settings = Settings()
