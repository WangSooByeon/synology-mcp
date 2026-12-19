"""사람마다 자기 권한에 맞춘 도움말."""

from __future__ import annotations

from .config import settings

# 권한별: (제목, 이렇게 말해 보세요 예시들)
SECTIONS: dict[str, tuple[str, list[str]]] = {
    "research": ("🔎 검색·후기 정리", [
        "\"이 키워드 새 후기 나오면 알려줘\" (정기 리서치 워치)",
        "\"구독한 블로그 새 글 요약해줘\" (RSS 다이제스트)",
        "\"로봇청소기 추천해줘, 협찬 글은 빼고\"",
        "\"제주 애월 맛집 블로그 후기 정리해줘\"",
        "\"이 블로그 글 요약해줘 https://...\"",
        "\"이 제품 유튜브 리뷰 요약해줘\"",
        "\"스마트스토어 사입 후보 '무선마우스' 쇼핑 트렌드 보여줘\" (네이버 데이터랩 쇼핑인사이트)",
    ]),
    "memory": ("🧠 나만의 기억", [
        "\"나는 가성비보다 디자인을 더 봐, 기억해줘\"",
        "\"내가 전에 찾아본 공기청정기 뭐였지?\"",
        "\"기억해 둔 거 보여줘\" / \"그 기억 지워줘\"",
    ]),
    "price": ("💸 최저가 추적·알림", [
        "\"로지텍 M650 최저가 알려줘\"",
        "\"이 상품 가격 추적해줘, 4만원 아래면 알려줘\" (쇼핑몰 상품 주소를 줘도 돼요)",
        "\"추적 중인 상품 보여줘\" / \"지금 가격 다시 확인해줘\"",
        "\"새 알림 있어?\" (가격이 내려가면 Claude 알림함에 쌓여요)",
    ]),
    "nas_files": ("📁 NAS 파일·문서", ["\"NAS에서 보험 서류 찾아줘\"", "\"문서에서 계약서 찾아줘\" (스캔 PDF·사진 문서도 읽어요)", "\"방금 정리한 거 NAS에 저장해줘\"", "\"우분투 ISO를 NAS pub 폴더에 받아줘\""]),
    "notes": ("📒 내 노트 (옵시디언 폴더)", ["\"오늘 한 거 옵시디언에 정리해줘\"", "\"옵시디언에서 카톡 알림 설정 찾아줘\"",
                                       "(브라우저에서 mcp주소/notes 로 보고, 덧붙이고, 고칠 수도 있어요)"]),
    "nas_status": ("🖥️ NAS 상태", ["\"NAS 상태 어때?\" (용량·온도·디스크 건강)", "\"NAS 건강 이상 있어?\" (이상이 생기면 알아서 알림도 와요)"]),
    "photos": ("🖼️ 사진 정리", ["\"2024년 사진 날짜별로 정리 계획 보여줘\"", "\"똑같은 사진 찾아줘\" (지우지 않고 따로 모아요)", "\"바다에서 찍은 사진 찾아줘\" (먼저 \"사진 의미 색인해줘\")", "\"비슷한 사진 중복 찾아줘\""]),
    "location": ("📍 위치 기록", ["\"어제 내가 다닌 곳 정리해줘\"", "\"이번 여행 경로 NAS에 저장해줘\""]),
    "gemini": ("✨ 제미니 의견", ["\"이거 제미니한테도 물어보고 비교해줘\"", "\"이거 제미니 프로로도 물어봐\" (pro = 더 똑똑한 모델, 유료일 수 있어요)"]),
    "openrouter": ("🤖 다른 AI 의견", ["\"딥시크한테도 물어봐\"", "\"다른 AI 의견도 들어봐\"",
                                    "\"이거 AI들한테 따로 물어서 비교해줘\" (무료 모델 3곳, 나란히 비교)",
                                    "\"제미니 한도 걸리면 오픈라우터 무료 모델로 대신 답해줘\""]),
    "browser": ("🧭 브라우저 대신 조작", ["\"코레일에서 토요일 부산 가는 KTX 남은 자리 봐줘\"",
                                    "\"이 사이트에서 검색창에 ○○ 넣고 결과 알려줘\"",
                                    "(결제·예약 확정·글 올리기는 꼭 먼저 물어봐요)"]),
    "naver_login": ("📚 네이버 로그인으로 읽기", ["\"이 네이버 웹소설 회차 읽어줘 https://...\""]),
    "comments": ("💬 블로그 댓글 (승인 후 한 건씩)", ["\"이 글에 댓글 초안 써줘\" → 확인 후 \"좋아, 달아줘\""]),
    "claude": ("🟠 카톡 챗봇에서 Claude", ["카톡 채널에서 물어보면 Claude가 답해요 (돈이 드는 기능, \"사용량\"으로 확인)"]),
    "admin": ("👑 가족 관리 (주인)", [
        "\"엄마 초대 링크 만들어줘\" / \"초대 목록 보여줘\"",
        "\"등록된 계정 보여줘\" / \"아빠한테 NAS 파일도 허용해줘\"",
        "\"엄마 비밀번호를 ○○○○○○○○로 바꿔줘\"",
        "\"텔레그램 chat id 찾아줘\" (가족 알림 연결용)",
        "\"정기 브리핑 상태 보여줘\" / \"장마감 브리핑 지금 한 번 돌려봐\" (NAS가 제미니로 직접 써서 카톡 전송)",
        "\"감사 대시보드 보여줘\" (누가 뭘 얼마나 썼는지)",
        "\"백업 만들어줘\" (암호화 백업/복원)",
    ]),
}


def build(user, topic: str = "") -> str:
    is_owner = user.name == "owner"
    name = settings.owner_id if is_owner else user.name
    perms = [p for p in SECTIONS if user.can(p)]
    if topic:
        t = topic.strip()
        words = {"research": "검색 후기 리서치 유튜브 블로그", "memory": "기억 메모", "price": "가격 최저가 추적 알림 쇼핑 카톡",
                 "nas_files": "파일 NAS", "notes": "노트 옵시디언 메모 기록", "nas_status": "상태 NAS", "photos": "사진", "location": "위치 여행 경로",
                 "gemini": "제미니", "openrouter": "AI 딥시크 비교", "browser": "브라우저 조작 사이트 예약 클릭", "naver_login": "웹소설 네이버", "comments": "댓글",
                 "admin": "가족 초대 계정 관리 비밀번호", "claude": "클로드 Claude 챗봇 카톡"}
        hit = [p for p in perms if t in p or t in SECTIONS[p][0] or any(w in t or t in w for w in words.get(p, "").split())]
        if hit:
            perms = hit
    out = [f"# {name} 님 도움말", "Claude에게 아래처럼 편하게 말하면 돼요. 정확한 명령어는 없어도 돼요.", ""]
    for p in perms:
        title, ex = SECTIONS[p]
        out.append(f"## {title}")
        out += [f"- {e}" for e in ex]
        out.append("")
    out += [
        "## ⚙️ 내 설정",
        "- 비밀번호 바꾸기: \"내 비밀번호 바꿔줘\" (지금 비밀번호와 새 비밀번호를 말하면 돼요)"
        if not is_owner else "- 주인 비밀번호: NAS 프로젝트 설정의 OWNER_PASSWORD 에서 바꿔요",
    ]
    if user.can("nas_status"):
        out += ["## 🖥️ NAS·도커 한눈에",
                "- \"NAS 한눈에 보여줘\" (시스템·도커·주요 서비스 요약)",
                "- \"도커 컨테이너 상태 보여줘\" / \"naver-mcp 로그 보여줘\"",
                "- \"traccar 컨테이너 재시작해줘\" (허락 받은 뒤에만 실행)"]
    if is_owner and settings.admin_api_token:
        out += ["## 🛠️ 관리 대시보드 API (피클 미니앱용)",
                "- `GET /api/admin/status` · `GET/POST /api/admin/config` · `POST /api/admin/test`",
                "- 인증: `Authorization: Bearer <ADMIN_API_TOKEN>` (.env 의 ADMIN_API_TOKEN)",
                "- `POST /api/admin/config` 로 API 키를 바꾸면 컨테이너 재빌드 없이 바로 반영돼요"]
    if user.can("price"):
        out.append("- 알림: 따로 설정 안 해도 Claude 알림함에 쌓여요. \"새 알림 있어?\"라고 물어보세요.")
        out.append("- 카톡으로도 받기: \"카톡 알림 연결해줘\" → 나온 링크에서 카카오 로그인·동의 한 번이면 끝 "
                   "(끄기: \"카톡 알림 꺼줘\")")
        out.append("- 나에게 보내기: \"이 요약 카톡으로 보내줘\" (긴 글은 여러 개로 나눠 가요)")
    if settings.kakao_skill_secret:
        out.append("- 💬 카톡 챗봇: \"카톡 챗봇 연결해줘\" → 나온 코드를 카톡 채널에 \"연결 123456\"으로 보내면, "
                   "그다음부터 카톡에서 바로 물어볼 수 있어요 (다른 가족은 내 대화를 못 봐요)")
    locked = [SECTIONS[p][0] for p in SECTIONS if p not in [q for q in SECTIONS if user.can(q)] and p != "admin"]
    if locked and not is_owner:
        out += ["", "## 🔒 주인에게 부탁하면 쓸 수 있는 기능", "- " + ", ".join(locked)]
    return "\n".join(out)
