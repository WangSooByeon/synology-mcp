# 네이버·웹 리서치 MCP 서버 (시놀로지 NAS용)

Claude나 Gemini가 **네이버 블로그·쇼핑·웹을 직접 검색하고 글 본문까지 읽은 뒤**, 협찬글과 중복을 걸러내고 출처를 달아 답하게 해 주는 MCP 서버입니다. 시놀로지 NAS의 Container Manager(도커)에서 돌리고, 폰의 Claude 앱에서도 쓸 수 있습니다.

**가족·친구와 같이 쓸 수 있어요.** 사람마다 아이디/비밀번호로 로그인하고, 기억과 가격 추적은 각자 따로 저장됩니다. NAS 파일·사진 정리·NAS 상태·댓글 같은 민감한 기능은 주인만 쓰고, 필요하면 사람별로 허용할 수 있어요.

## 들어 있는 도구

| 분류 | 도구 | 하는 일 |
|---|---|---|
| 리서치 | `research` | 핵심 기능. 네이버 블로그 + 웹(+ 상품 모드면 쇼핑 최저가, 카페) 검색 → 상위 글 본문 수집 → 협찬 표기 글/중복 제외 → 출처 번호 붙인 자료로 정리. 관련 **기억**도 함께 붙여 줌 |
| | `naver_search` | 네이버 블로그/쇼핑/웹문서/뉴스/카페/지식iN 검색 목록 |
| | `place_search` | 카카오맵 장소 검색 (식당·카페 등, 주소·전화·지도 링크) |
| | `web_search` | 일반 웹 검색 (Tavily → 다음 → DuckDuckGo). 네이버 화면 검색이 막히면 Tavily로 네이버 블로그·카페·뉴스를 대신 찾음 |
| | `read_page` | 페이지 본문만 깔끔하게 추출 (네이버 블로그 iframe 처리, 필요하면 헤드리스 브라우저, 주인은 네이버 로그인으로 웹소설·카페도) |
| | `browser_open` / `browser_act` / `browser_close` | NAS 안 브라우저를 직접 조작 (검색창 입력, 버튼·탭 누르기, 옵션 고르기). 화면 대신 '누를 수 있는 것 [번호] + 페이지 글'을 글자로 돌려줌. 주인 전용(권한 `browser`) |
| 쇼핑 트렌드 | `naver_shopping_trend` | 네이버 데이터랩 쇼핑인사이트로 분야별·키워드별·기기/성별/연령별 검색 클릭 추이를 깔끔히 요약 (스마트스토어 사입 상품 리서치용). `NAVER_CLIENT_ID`/`NAVER_CLIENT_SECRET`(데이터랩 API를 켠 키) 필요 |
| 다른 AI | `ask_openrouter` | OpenRouter로 DeepSeek·Qwen·Llama 등 다른 AI(기본 무료 모델 자동, 모두 바쁘면 `openrouter/free` 자동 라우터)에게 물어보고 비교 (주인 키, 기본 주인만) |
| AI 비교 | `compare_ai` | 같은 질문을 서로 다른 회사 AI 여러 곳(기본 무료 모델 3곳)에 동시에 따로 물어 나란히 보여 주고, Claude가 공통점·차이점 정리 (OpenRouter 권한) |
| 제미니 | `ask_gemini` | Claude가 Google Gemini에게(최신 모델 자동 선택: Helium → Flash, pro는 Carbon) 두 번째 의견을 물어보고(구글 검색 출처 포함) 자기 답과 비교 (주인 API 키, 기본 주인만). 무료 한도(429)·장애 시 `OPENROUTER_API_KEY`가 있으면 OpenRouter 무료 모델로 자동으로 대신 답함 |
| 유튜브 | `youtube_search` | 유튜브 영상 검색 (리뷰 영상 찾기) |
| | `youtube_transcript` | 영상 자막을 타임스탬프와 함께 가져와 요약할 수 있게 해 줌 |
| 메모리 | `memory_save` / `memory_search` / `memory_delete` | 취향·결론·메모를 NAS에 저장하고 다음 검색 때 참고. 검색 기록은 자동 저장. Claude·Gemini가 같은 기억을 공유 |
| 최저가 추적 | `shop_search` / `product_price` / `price_watch_add` / `price_watch_list` / `price_history` / `price_watch_remove` | 상품 등록 → NAS가 몇 시간마다 최저가 확인(네이버 쇼핑 → 막히면 다나와) → 내려가면 폰으로 알림. 상품 페이지 주소(다나와·11번가·G마켓·스마트스토어 등)를 주면 그 가격을 직접 추적 |
| NAS 파일 | `nas_find_files` / `nas_list_folder` / `nas_read_file` / `nas_save_note` / `nas_download` | 연결한 공유 폴더에서 파일 찾기·읽기, 리서치 결과를 NAS에 저장, 인터넷 파일(ISO 등)을 NAS로 내려받기 |
| NAS 상태 | `nas_status` / `nas_health_status` | CPU·메모리, 볼륨 용량, 디스크 온도·SMART. 디스크 SMART 이상·온도·볼륨 용량(기본 90%)을 주기 점검해 이상 시에만 알리고 정상 복귀도 알림 (`NAS_HEALTH_*` 환경변수) |
| 사진 정리 | `photo_organize_plan` / `photo_find_duplicates` / `photo_apply` / `photo_undo` | 촬영일별 폴더 정리, 날짜형 이름 바꾸기, 똑같은 사진 찾기(`similar=True`면 리사이즈·압축된 유사 사진까지). **항상 계획을 먼저 보여주고 승인 후 실행**, 되돌리기 가능, 삭제 없음 |
| NAS 요약·도커 | `nas_overview` / `docker_containers` / `docker_logs` / `docker_restart` | NAS 한눈에 요약(시스템+도커+서비스 연결), Container Manager 컨테이너 목록·리소스, 최근 로그, 재시작(`confirmed=True` 일 때만, 이 서버 자신의 컨테이너는 막음). DSM 설정 시에만 도구 목록에 표시 |
| 관리 API (HTTP) | `GET /api/admin/status` · `GET/POST /api/admin/config` · `POST /api/admin/test` · `GET/POST/DELETE /api/admin/users` · `POST/DELETE /api/admin/chat` · `GET /api/admin/audit` | 피클 미니앱 대시보드·NAS AI 채팅용. `ADMIN_API_TOKEN` Bearer 인증, API 키를 `DATA_DIR/runtime_config.json`에 저장해 재빌드 없이 즉시 반영, 연동 연결 테스트, 사용자 관리, AI 채팅(무료 모델 우선, MCP 도구 자동 호출) |
| 위치 기록 | `location_devices` / `location_now` / `location_timeline` / `location_export` | Traccar에 쌓인 휴대폰 위치로 날짜별 머문 곳(식당·카페 이름까지)·이동 거리 정리, 여행 일지, GPX·지도 파일을 NAS(원드라이브 동기화 폴더)에 저장 |
| 알림 | `kakao_alert_connect` / `kakao_alert_disconnect` / `my_alerts` / `notify_test` / `telegram_find_chat_ids` | Claude 안 알림함(텔레그램·ntfy 없어도 가격 알림이 쌓이고, 다른 도구를 쓸 때 "🔔 새 알림"으로 알려 줌), 텔레그램·ntfy 시험 알림과 원인 안내, 봇에게 말 건 사람의 chat id 찾기 (가족 등록용) |
| 도움말 | `help` / `set_my_alerts` | 로그인한 사람 권한에 맞춘 기능 안내·예시 문장, 내 알림(ntfy·텔레그램) 직접 설정 |
| 사용자 관리 | `user_invite` / `invite_list` / `invite_revoke` / `whoami` / `user_add` / `user_list` / `user_update` / `user_remove` / `change_my_password` | 가족 계정 만들기·권한·비밀번호 지정/재발급·삭제 (주인만), 본인 비밀번호 바꾸기 (누구나) |
| 댓글 (기본 꺼짐) | `comment_preview` / `comment_post` / `comment_history` / `naver_login_status` | 블로그 글을 읽고 댓글 초안 → **사용자가 승인한 것만** 한 건씩 게시 |
| 노트 | `obsidian_search` / `obsidian_list` / `obsidian_read` / `obsidian_write` | 옵시디언 보관함 노트 검색·목록·읽기·쓰기 |
| 브리핑 | `briefing_status` / `briefing_run` / `briefing_toggle` | 정기 브리핑 상태 확인·즉시 실행·켜고 끄기 (주인) |
| 카톡 | `kakao_chat_link` / `kakao_chat_history` / `send_me_message` | 카톡 챗봇 연결·대화 기록·나에게 메시지 보내기 |
| 감사·백업 | `audit_dashboard` / `backup_export` / `backup_list` / `backup_import` | 누가 어떤 도구를 얼마나 썼는지 감사 로그·사용량 대시보드, 서버 데이터 암호화 백업/복원 (주인만). 관리 API `GET /api/admin/audit` 로도 조회 |
| RSS | `rss_add` / `rss_list` / `rss_remove` / `rss_digest` | RSS/Atom 피드 구독과 최신 글 요약. 아침 브리핑에도 포함 |
| 리서치 워치 | `research_watch_add` / `research_watch_list` / `research_watch_remove` | 키워드를 몇 시간마다 검색해 협찬 아닌 새 글만 알림 |
| 문서 검색 | `nas_doc_index` / `nas_doc_search` | NAS 문서(txt/md/csv/log/json/pdf) 색인 후 출처 인용 검색. 스캔 PDF·이미지 문서는 tesseract OCR(한국어 포함)로 읽어 색인 (`OCR_ENABLED`/`OCR_LANG`) |
| 사진 의미 검색 | `photo_semantic_index` / `photo_semantic_search` | "바다에서 찍은 사진"처럼 말로 찾기. 메타데이터 + Gemini 비전 설명을 색인(점진적·재개 가능, 쿼터 `QUOTA_PHOTO_VISION_DAILY`). 키 없으면 메타데이터만 |
| 캘린더 | `calendar_today` / `calendar_upcoming` | CalDAV 일정 조회 (`CALDAV_URL`/`CALDAV_USER`/`CALDAV_PASSWORD` 설정 시에만 표시), 아침 브리핑 포함 |
| 기타 | `nas_download_status` / `nas_download_cancel` / `naver_api_check` | 다운로드 진행 상태, 네이버 API 키 연결 확인 |

협찬 판별은 "소정의 원고료", "제품을 제공받아", "쿠팡 파트너스", "체험단" 같은 표기를 찾아서 합니다. "내돈내산" 표기는 반대로 표시해 줍니다.

> 키·설정이 없는 기능의 도구(제미니·OpenRouter·카카오 장소·DSM·도커)는 도구 목록에 아예 나오지 않아요. `.env`를 바꾸거나 `POST /api/admin/config`로 키를 저장하면 컨테이너를 다시 빌드하지 않고 바로 도구가 켜집니다.

---

## 1. 준비물

### 1-1. 주인 비밀번호 정하기 (필수)
내가 로그인할 아이디(`OWNER_ID`, 기본 `admin`)와 비밀번호(`OWNER_PASSWORD`)를 정하세요. 밖에서 접속하는 서버라 **길고 어렵게** 하는 게 좋아요. 비밀번호 관리 앱으로 20자 이상 만들기를 추천해요.

### 1-2. 네이버 검색 API 키 (선택, 강력 추천)
없어도 블로그·웹·뉴스·카페는 브라우저로 검색되지만, 있으면 훨씬 빠르고 안정적이고 지식iN도 됩니다. 지금은 무료예요.

2026년 7월부터 네이버 개발자센터에서는 검색 API를 새로 신청할 수 없어서(“신규 등록할 수 없는 API”), **네이버 API HUB**(네이버클라우드)에서 키를 받아요.
1. [네이버클라우드](https://www.ncloud.com)에서 **NAVER API HUB** 상품 페이지를 찾아 **신청하기**
2. 회원가입(이메일) → 실명 인증 → **결제 수단 등록**(카드, 지금은 무료라 돈은 안 나가요)
3. API HUB 콘솔 → **+ 서비스 이용 신청** → 약관 동의
4. **+ Application 등록** → API에서 **검색(Search)** 선택, 이름은 영문(예: `synomcp`)
5. **인증 정보**에서 Client ID / Client Secret 복사 → 환경변수에
   ```yaml
   NAVER_HUB_CLIENT_ID: "Client ID"
   NAVER_HUB_CLIENT_SECRET: "Client Secret"
   ```
예전에 개발자센터에서 받은 검색 키가 있으면 `NAVER_CLIENT_ID/SECRET`도 계속 쓸 수 있어요.

**쇼핑 검색**: 네이버 쇼핑 검색 API는 2026년 7월에 끝났어요. 그래서 쇼핑·최저가 추적은 네이버 쇼핑 화면을 브라우저로 읽어서 가져와요(옛 개발자센터 쇼핑 키가 살아 있으면 그걸 먼저 씀). 네이버가 자동 접속을 막으면 실패할 수 있어요. 잘 되는지는 Claude에게 "네이버 API 확인해줘"(`naver_api_check`)로 볼 수 있어요.

---

## 2. NAS에 설치 (Container Manager)

1. **File Station**에서 `docker/naver-mcp` 폴더를 만듭니다.
2. 이 저장소의 `.env.example` 내용을 복사해 그 폴더에 `.env` 파일로 저장하고 값을 채웁니다.
   ```
   PUBLIC_URL=https://<내이름>.synology.me:8443   ← 3번에서 만들 주소
   OWNER_ID=admin
   OWNER_PASSWORD=1-1에서 정한 비밀번호
   NAVER_CLIENT_ID=...
   NAVER_CLIENT_SECRET=...
   ```
3. **Container Manager → 프로젝트 → 생성**
   - 프로젝트 이름: `naver-mcp`
   - 경로: 위에서 만든 `docker/naver-mcp`
   - 소스: "docker-compose.yml 만들기" 선택 후, 이 저장소의 `docker-compose.yml` 내용을 붙여넣기
4. 완료하면 이미지를 받아 자동으로 시작합니다.
5. 확인: 같은 와이파이에서 브라우저로 `http://NAS주소:8765/health` → `{"ok":true,...}` 가 보이면 성공.

> 저장소가 비공개라면 이미지도 비공개입니다. GitHub → 저장소 → Packages → 패키지 설정에서 **Change visibility → Public**으로 바꾸면 NAS에서 로그인 없이 받을 수 있어요 (이미지에는 비밀 정보가 없습니다).

---

## 3. 밖에서 HTTPS로 접속되게 하기

폰 앱의 Claude/Gemini는 인터넷을 통해 NAS에 접속하므로 **HTTPS 주소**가 필요합니다. DSM 기본 기능만으로 무료로 됩니다.

1. **제어판 → 외부 액세스 → DDNS → 추가**: 서비스 제공업체 `Synology`, 호스트 이름 예: `<내이름>.synology.me`
   ("Let's Encrypt 인증서 받기" 체크하면 인증서도 자동 발급)
2. **제어판 → 로그인 포털 → 고급 → 역방향 프록시 → 생성**
   - 소스: 프로토콜 `HTTPS`, 호스트 이름 `<내이름>.synology.me`, 포트 `8443`
   - 대상: 프로토콜 `HTTP`, 호스트 이름 `localhost`, 포트 `8765`
   - **고급 설정 → 시간 초과**: 연결/전송/응답 시간 초과를 모두 `300`초로 (리서치는 30초~1분 걸릴 수 있어요)
3. **공유기 포트포워딩**: 외부 `8443` → NAS IP의 `8443`
4. 확인: 폰 LTE에서 `https://<내이름>.synology.me:8443/health` 가 열리면 성공.

최종 MCP 주소는:
```
https://<내이름>.synology.me:8443/mcp
```
`.env`의 `PUBLIC_URL`이 이 주소의 앞부분(`https://<내이름>.synology.me:8443`)과 같아야 로그인이 됩니다.

> 공유기 포트포워딩을 못 하는 환경이면 `docker-compose.yml` 아래쪽의 Cloudflare Tunnel 부분을 쓰세요 (Cloudflare 계정과 도메인 필요).

---

## 4. Claude / Gemini에 연결

### Claude (웹·데스크톱·폰 앱 모두)
1. PC 브라우저(또는 폰 브라우저)에서 claude.ai → **설정 → 커넥터 → 커스텀 커넥터 추가**
2. 이름 `네이버 리서치`, URL `https://<내이름>.synology.me:8443/mcp` → 추가 → **연결**
3. 초록색 로그인 화면이 뜨면 아이디/비밀번호 입력 → 끝
4. 같은 Claude 계정이면 **폰의 Claude 앱에서도 자동으로** 쓸 수 있어요.

### Gemini
- **Gemini 앱/웹**: gemini.google.com → 설정 → 연결된 앱 → 맞춤 앱 추가 → 같은 주소 → 로그인.
  ⚠️ 2026년 12월 기준 이 기능은 **미국 거주 개인 계정만** 열려 있어 한국 계정에서는 메뉴가 안 보일 수 있습니다.
- **Gemini CLI (PC)**: `~/.gemini/settings.json` 에 넣으면 처음 쓸 때 브라우저로 로그인 화면이 떠요.
  ```json
  { "mcpServers": { "naver": { "httpUrl": "https://<내이름>.synology.me:8443/mcp" } } }
  ```

### 가족·친구 초대 링크 (추천)
Claude에게 **"엄마 초대 링크 만들어줘"** → 나온 링크(`https://내주소/join/...`)를 카톡으로 보내면, 받은 사람이 열어서 직접 아이디·비밀번호를 정해 가입해요. 링크는 한 번만 쓸 수 있고 기본 3일 뒤 만료돼요. 가입 화면에 Claude 연결 방법도 나와요. 가입하면 주인에게 알림이 와요.
- "초대 목록 보여줘" (`invite_list`), "엄마 초대 취소해줘" (`invite_revoke`)

### 가족·친구 추가하기 (5~6명)
각자 **자기 Claude(또는 Gemini) 계정**에 위와 같은 방법으로 커넥터를 추가하고, 주인이 만들어 준 아이디/비밀번호로 로그인하면 됩니다.

계정 만들기는 두 가지 방법 중 편한 걸로:
- **Claude에게 말로**: "엄마 계정 만들어줘" → 아이디·비밀번호·연결 방법을 알려줘요. "지수는 NAS 파일도 보게 해줘", "엄마 비밀번호 다시 만들어줘", "지수 계정 삭제해줘" 도 돼요.
- **NAS에서 명령으로** (SSH): `sudo docker exec naver-mcp python -m app.users add 엄마`

| 기능 | 가족 기본값 |
|---|---|
| 검색·리서치·유튜브 | ✅ |
| 기억 (각자 따로) | ✅ |
| 가격 추적 (각자 따로, 알림도 각자) | ✅ — 알림 받으려면 "엄마 알림은 ntfy 주소 ○○로 해줘" |
| NAS 파일 찾기·저장 | ❌ (허용 가능) |
| NAS 상태 | ❌ (허용 가능) |
| 사진 정리 | ❌ (허용 가능) |
| 네이버 댓글 (주인 계정으로 달림) | ❌ (허용 가능, 비추천) |
| 위치 기록 | ❌ (허용하면 **자기 휴대폰 기록만** 볼 수 있게 지정) |

- 로그인은 한 번 하면 계속 유지돼요 (최대 6개월). 비밀번호를 다시 만들거나 계정을 지우면 바로 끊겨요.
- 로그인 실패가 10분에 10번 넘으면 잠시 막혀요.
- 예전 방식인 비밀 주소(`/mcp/<MCP_AUTH_TOKEN>`)도 주인용으로 계속 쓸 수 있어요.

---

## 5. 추가 기능 설정 (선택)

`.env`를 고친 뒤에는 Container Manager → 프로젝트 → `naver-mcp` → **다시 시작**하세요.

### 5-1. 가격 알림 받기
가격이 내려가면 폰으로 알림을 받으려면 둘 중 하나를 설정하세요.

**ntfy (제일 쉬움)**
1. 폰에 **ntfy** 앱 설치 → `+` → 주제 이름에 남이 못 맞힐 이름 입력 (예: `price-7q2x9k`)
2. `.env`에 `NTFY_URL=https://ntfy.sh/price-7q2x9k`

**텔레그램**
1. 텔레그램에서 `@BotFather` → `/newbot` → 봇 토큰 받기 → `TELEGRAM_BOT_TOKEN`
2. 만든 봇에게 아무 말이나 보낸 뒤, 브라우저로 `https://api.telegram.org/bot<토큰>/getUpdates` 열기 → `"chat":{"id":숫자` 의 숫자를 `TELEGRAM_CHAT_ID`에

### 5-2. NAS 파일 찾기 / 저장
`docker-compose.yml`의 `volumes`에 찾고 싶은 공유 폴더를 `:ro`(읽기 전용)로 연결합니다. 기본값은 `homes`, `photo`입니다. 없는 폴더 줄은 지우세요 (없는 폴더가 있으면 시작이 안 돼요).
리서치 결과는 `docker/naver-mcp/saved` 폴더에 저장됩니다.

**인터넷 파일 내려받기** (`nas_download`): "우분투 ISO를 pub/우분투 폴더에 받아줘"처럼 말하면 ISO·설치 프로그램 같은 큰 파일을 NAS가 직접 받아요.
- 저장할 공유 폴더를 `:ro` **없이** 연결해야 해요. 기본값은 `/volume1/pub:/nas/pub` 입니다 (pub 공유 폴더가 없으면 이 줄을 지우거나 바꾸세요).
- 뒤에서 받으니 진행 상황은 "다운로드 어디까지 됐어?" (`nas_download_status`)로 확인해요. 받는 동안은 `이름.part`로 보여요.
- sha256을 주면 다 받은 뒤 맞는지 확인하고, 다르면 `.bad`로 남겨요. 집 안 네트워크 주소로는 받지 않아요.

### 5-3. 사진 정리
`docker-compose.yml`에서 사진 공유 폴더를 `/photos`로 연결합니다 (기본값 `/volume1/photo`). 동작 방식:
1. "MobileBackup 폴더 사진을 연/월 폴더로 정리해줘" → Claude가 **계획**을 보여줌 (몇 개가 어디로 가는지, 날짜를 무엇으로 판단했는지)
2. "좋아, 실행해" 라고 해야만 실제로 옮김
3. 마음에 안 들면 "방금 정리한 거 되돌려줘" → 원래 자리로
- 촬영일은 사진 속 촬영정보(EXIF) → 파일 이름의 날짜 → 파일 수정 시각 순으로 판단합니다.
- 중복 찾기는 내용이 완전히 같은 파일만 찾고, 사본은 **지우지 않고** `_중복확인` 폴더로 옮깁니다. 확인 후 File Station에서 직접 지우세요.
- 처음에는 작은 폴더로 시험해 보세요. 실행 전에 Hyper Backup이나 스냅샷이 있으면 더 안심이에요.

### 5-4. NAS 상태 보기
1. DSM **제어판 → 사용자 → 생성**으로 상태 조회 전용 계정을 만들고 **administrators** 그룹에 넣습니다 (2단계 인증 끈 계정이어야 해요).
2. `.env`에 `DSM_URL=http://NAS내부IP:5000`, `DSM_USER`, `DSM_PASSWORD` 입력.
   이 계정 비밀번호는 NAS 안의 `.env`에만 저장되고 밖으로 나가지 않습니다.
3. 이제 Claude에게 "NAS 상태 어때?"(`nas_status`) 말고도 **"NAS 한눈에 보여줘"**(`nas_overview` — 시스템+도커+주요 서비스 연결을 한 번에), **"도커 컨테이너 상태 보여줘"**(`docker_containers`), **"naver-mcp 로그 보여줘"**(`docker_logs`)를 쓸 수 있어요.
4. 컨테이너 재시작(`docker_restart`)은 사용자가 채팅에서 허락한 뒤에만(`confirmed=True`) 실행되고, 이 MCP 서버 자신의 컨테이너(`naver-mcp`)는 재시작하지 않아요. Container Manager 패키지가 설치돼 있어야 도커 도구가 동작합니다.

### 5-5. 위치 기록 (Traccar) — 여행 경로·머문 곳 자동 정리
휴대폰이 GPS 위치를 NAS로 보내고, Claude가 "오늘 어디 다녔는지"를 가게 이름까지 정리해 줍니다.

**① NAS에 Traccar 설치**
1. `docker-compose.yml` 아래쪽 `traccar:` 부분의 `#`을 지우고, File Station에서 `docker/naver-mcp/traccar/data`, `traccar/logs` 폴더를 만듭니다.
2. Container Manager → 프로젝트 → `naver-mcp` → **빌드**(또는 다시 시작)
3. 집 와이파이에서 `http://NAS주소:8082` 접속 → 처음 화면에서 관리자 계정(이메일·비밀번호) 만들기
4. `.env`에 `TRACCAR_URL=http://traccar:8082`, `TRACCAR_USER=그 이메일`, `TRACCAR_PASSWORD=그 비밀번호`

**② 밖에서 휴대폰이 위치를 보낼 수 있게 (HTTPS)**
1. DSM 역방향 프록시를 하나 더 만들기: 소스 `HTTPS` `<내이름>.synology.me` 포트 `5443` → 대상 `HTTP` `localhost` `5055`
2. 공유기 포트포워딩 `5443` 추가
3. Traccar 웹(8082)은 **밖에 열지 마세요.** 집에서만 쓰거나, 열려면 강한 비밀번호와 HTTPS로만.

**③ 휴대폰에 Traccar Client 설치**
1. 앱스토어/플레이스토어에서 **Traccar Client** 설치
2. 앱의 **기기 식별자(Device identifier)** 숫자를 확인 → Traccar 웹 → 기기 추가에 같은 숫자와 이름(예: `내폰`) 입력
3. 앱 설정: 서버 주소 `https://<내이름>.synology.me:5443`, 위치 정확도 **높음**, 간격 60초 정도 → 서비스 켜기
4. 아이폰은 위치 권한 **항상 허용**, 안드로이드는 **배터리 최적화 제외**를 해 두세요.
5. 여행 전에 집 근처에서 하루 시험해 보세요.

**④ 가게 이름 찾기 (국내)**
[카카오 개발자](https://developers.kakao.com) → 내 애플리케이션 → 앱 만들기 → **REST API 키**를 `.env`의 `KAKAO_REST_KEY`에. (앱 설정에서 **카카오맵** 사용을 켜야 할 수 있어요.) 키가 없거나 해외면 OpenStreetMap으로 찾습니다.

**⑤ 원드라이브로 자동 백업**
`location_export`는 `docker/naver-mcp/saved/여행이동경로` 폴더에 GPX·지도·기록 파일을 저장해요. DSM **Cloud Sync** 앱 → OneDrive 연결 → 로컬 폴더를 이 폴더로, 원격 폴더를 원드라이브 `여행이동경로`로 지정하면 끝.

**⑥ 가족 위치**
가족 휴대폰도 Traccar에 기기로 등록할 수 있어요. 가족에게는 "엄마는 엄마폰 위치만 보게 해줘"처럼 **본인 기기만** 허용하세요. 위치는 매우 민감한 정보라 본인 동의 없이 등록하지 마세요.

물어보는 예:
- "어제 내가 다닌 곳 정리해줘" / "12월 20일부터 23일까지 제주 여행 일지 써줘"
- "오늘 경로 NAS에 저장해줘" (지도 파일은 PC 브라우저로 열면 지도로 보여요)

### 5-6. 네이버 로그인으로 읽기 (웹소설·시리즈·카페, 주인만)
로그인해야 보이는 네이버 페이지(웹소설, 시리즈, 가입한 카페 글 등)를 **주인 계정의 로그인 상태**로 읽어요. 유료·미구매 회차처럼 계정에 권한이 없는 내용은 읽지 않습니다.

1. PC 크롬에서 naver.com에 로그인
2. `F12` → **Application** → 왼쪽 **Cookies** → `https://www.naver.com`
3. `NID_AUT`, `NID_SES` 두 값을 복사
4. Container Manager → 프로젝트 → **중지** → 편집 → environment에 한 줄 추가 후 저장 → **시작**
   ```yaml
   NAVER_COOKIES: "NID_AUT=복사한값; NID_SES=복사한값"
   ```
5. Claude에게 "네이버 로그인 상태 확인해줘"

⚠️ 이 값은 비밀번호와 같아요. 채팅·카톡에 붙여넣지 마세요. 네이버에서 로그아웃하거나 시간이 지나면 풀리니, 그때 다시 복사해 넣으면 됩니다. 기본은 주인만 쓸 수 있어요.

### 5-6-0. 카카오(다음) 검색 키 (선택, 무료, 카드 불필요)
키 하나로 ① 네이버가 막힐 때 **다음 블로그·카페·웹 검색**으로 대신 찾고 ② **카카오맵 장소 검색**(`place_search`) ③ 위치 기록의 장소 이름 찾기까지 돼요.
1. [카카오 개발자 내 애플리케이션](https://developers.kakao.com/console/app) → 카카오 계정 로그인 → **애플리케이션 추가하기** (앱 이름 아무거나, 예: synomcp)
2. 만든 앱 → **앱 키**(또는 플랫폼 키)에서 **REST API 키** 복사
3. 장소 검색을 쓰려면 앱 설정의 **카카오맵** 메뉴에서 **사용 설정 ON**
4. Container Manager → 프로젝트 → 중지 → 편집 → environment에 한 줄 → 저장 → 빌드 → 시작
```yaml
KAKAO_REST_KEY: "REST API 키"
```
`/health`에서 `"kakao":true`, Claude에게 "네이버 API 확인해줘"로 확인.

**카톡으로 알림 받기 (가족 각자)** — 같은 카카오 앱에서:
1. **카카오 로그인** → 사용 설정 **ON**
2. **플랫폼 키 → REST API 키**(또는 카카오 로그인 → Redirect URI)에 `https://내주소/kakao/callback` 등록
3. **카카오 로그인 → 동의항목**에서 **카카오톡 메시지 전송(talk_message)** 을 **선택 동의**로 설정
4. **Client Secret**이 켜져 있으면 그 값을 `KAKAO_CLIENT_SECRET: "..."` 로 environment에 추가
5. 제품 링크 관리 → **웹 도메인**에 `https://내주소` 등록 (카톡 메시지의 '자세히 보기' 버튼용)
그다음 각자 Claude에게 **"카톡 알림 연결해줘"** → 링크 열기 → 카카오 로그인·동의 → 카톡 '나와의 채팅'에 시험 메시지가 오면 끝.

### 5-6-1. Tavily 웹 검색 키 (선택, 무료)
네이버가 막힐 때 블로그·웹 검색이 훨씬 안정적이 돼요. [app.tavily.com](https://app.tavily.com)에서 가입하면 무료 키(`tvly-`로 시작)를 줘요. 무료는 한 달 1,000회 정도라 리서치 한 번에 1~2회 써요.
Container Manager → 프로젝트 → 중지 → 편집 → environment에 한 줄 추가 → 저장 → 빌드 → 시작
```yaml
TAVILY_API_KEY: "tvly-복사한키"
```
`/health`에서 `"tavily":true` 확인.

### 5-7. 제미니도 같이 쓰기 (ask_gemini)
Claude에게 "제미니한테도 물어봐"라고 하면 Claude가 제미니 답을 받아와서 자기 답과 비교해 줘요.

1. PC에서 [Google AI Studio API 키](https://aistudio.google.com/apikey) 페이지에 구글 계정으로 로그인
2. **API 키 만들기(Create API key)** → 만들어진 키 **복사**
3. Container Manager → 프로젝트 → **중지** → **편집** → environment에 한 줄 추가 후 저장
   ```yaml
   GEMINI_API_KEY: "복사한키"
   ```
4. **작업 → 빌드**(또는 이미지 다시 받기)로 최신 이미지를 받은 뒤 **시작**
5. 브라우저로 `https://내주소/health` 열어서 `"gemini":true` 확인
6. Claude에게 "로봇청소기 추천을 제미니한테도 물어보고 비교해줘"

- 모델은 기본(`GEMINI_MODEL: "auto"`)이면 그때그때 쓸 수 있는 **최신 무료·빠른 모델**을 자동으로 고릅니다: **Gemini Helium**(2026-12-18 출시, Gemini 4 세대) → Gemini Hydrogen → 최신 Flash → Flash-Lite 순.
  Gemini 4 세대부터는 모델 이름에 `flash`/`pro` 대신 **Helium·Hydrogen·Neon·Carbon·Argon** 같은 고유 이름을 써요. `pick_model` 이 그 이름도 알아서 최신 세대를 고르고, 모델이 없어졌거나(404) 한도·혼잡(429)이면 다음 후보로 자동으로 다시 시도합니다.
- 더 똑똑한 모델을 쓰려면 `GEMINI_MODEL: "pro"` → **Gemini Carbon**(가장 강한 추론, 유료) → Gemini Neon → Gemini Argon(2026-12-15 폐지, Carbon 자동 연결) 순. 무료 한도가 작거나 유료일 수 있어요.
- 특정 모델을 직접 지정할 수도 있어요 (예: `GEMINI_MODEL: "gemini-helium"`, `"gemini-4-carbon"`). 자세한 목록은 [Gemini 모델 안내](https://aistudio.google.com/docs/models)를 보세요.
- 무료로도 쓸 수 있지만 하루 사용량 한도가 있어요. 결제 정보를 등록하지 않으면 요금이 나가지 않아요.
- 키는 비밀번호와 같아요. 채팅에 붙여넣지 마세요. 가족에게 쓰게 하려면 `user_update`로 `gemini` 권한을 주세요.

### 5-7-1. OpenRouter (다른 AI 모델, 선택)
[openrouter.ai/keys](https://openrouter.ai/keys)에서 키(`sk-or-`로 시작)를 받아 environment에 넣고 저장 → 빌드 → 시작.
```yaml
OPENROUTER_API_KEY: "sk-or-복사한키"
# OPENROUTER_MODEL: "free"   # 기본: 무료 모델 자동 선택. 특정 모델은 이름을 넣기
```
Claude에게 "딥시크한테도 물어봐", "다른 AI 의견도 들어봐"라고 하면 돼요. 무료 모델은 붐비면 다른 무료 모델로 자동으로 넘어가요.

### 5-7-2. 정기 브리핑을 NAS가 직접 (Claude 사용량 0)

NAS가 정해진 시각에 네이버 증시 API·뉴스를 모으고 **Gemini**(구글 검색 포함, 안 되면 **OpenRouter** 무료 모델)로
글을 써서 카톡(연결돼 있으면)·Claude 알림함으로 보내요. 결과는 `MCP/Claude/브리핑/YYYY-MM-DD 종류.md` 에 저장되고,
쓰기 전에 지난 같은 종류 2개를 읽어 반복을 피하고 '다음 번 개선점'을 반영해요.

| 종류 | 시각 (한국) | 내용 |
|---|---|---|
| 아침브리핑 | 매일 07:45 | 뉴스, 국내·미국 지수, 환율, 금값, 창원 날씨·미세먼지 |
| 증시브리핑 | 평일 08:20 | 미국 시장·SOX, 금리·달러·유가, 보유 종목 뉴스·공시, 금값 |
| 장마감 | 평일 15:40 (휴장일 건너뜀) | 종가·수급·업종·환율, 보유 종목 종가, 금값 |
| 항공권 | 매일 08:47·19:47 (~2027-03-10) | 김해↔제주 왕복 최저가가 5만원 이하일 때만 알림 |

- 필요한 것: `GEMINI_API_KEY` 또는 `OPENROUTER_API_KEY`, 카톡으로 받으려면 주인 카톡 알림 연결.
- Claude에게: "정기 브리핑 상태 보여줘"(briefing_status), "증시 브리핑 지금 돌려봐"(briefing_run), "항공권 알림 꺼줘"(briefing_toggle).
- 시각·종목은 `app/briefings.py` 의 `JOBS`, `HOLDINGS`, `FLIGHT` 에서 바꿔요.

### 5-8-1. 브라우저 대신 조작 (browser_open / browser_act, 주인만)

따로 설정할 것은 없어요. 주인은 바로 쓸 수 있고, 가족은 `user_update` 로 `browser` 권한을 주면 써요.

- NAS 안에서 도는 브라우저라 노트북 화면이나 노트북에 로그인된 사이트는 못 씁니다. (주인 네이버 로그인은 `use_naver_login=True` 로 쓸 수 있어요.)
- 공유기·DSM 같은 집 안 네트워크 주소는 열지 않아요.
- 비밀번호·카드번호 칸에는 입력하지 않고, 파일 올리기도 안 돼요.
- 결제·주문·예약 확정·신청·글/댓글 올리기·삭제·가입·약관 동의 버튼은 서버가 먼저 멈추고, 사용자가 채팅에서 허락해야 누릅니다.
- 사람마다 브라우저 2개까지, 5분 안 쓰면(길어도 20분 뒤) 자동으로 닫혀요. 서버 전체로는 2개까지 열려요.
- 60초마다 오래된 세션을 자동으로 정리하고, Chromium이 다시 시작되면 남아 있던 세션도 자동으로 닫아요.
- 동시에 여는 탭 수는 `.env` 의 `MAX_BROWSER_PAGES`(기본 4)로 조절해요. 메모리가 부족하면 2~3으로 낮추고, 컨테이너에는 `mem_limit: 3g`·`shm_size: 1gb`·`init: true`가 들어 있습니다.

### 5-8-2. 관리 HTTP API (`/api/admin/...`) 와 재배포 없는 설정 변경
피클 미니앱 대시보드에서 서버·NAS 상태를 보고, API 키를 바꾸고, 연결을 시험해 볼 수 있는 JSON API예요.

`.env`에 `ADMIN_API_TOKEN`(임의의 긴 문자열)을 넣고 컨테이너를 다시 시작하면 켜져요. **비어 있으면 관리 API는 503으로 꺼져 있어요.**
```yaml
ADMIN_API_TOKEN: "아무도 모를 긴 문자열"
# ADMIN_CORS_ORIGINS: "https://피클미니앱주소"   # 기본 비어 있음 (쉼표로 여러 개 지정 가능)
```
모든 요청에 `Authorization: Bearer <ADMIN_API_TOKEN>` 헤더가 필요해요. (MCP 로그인과 별개인 관리용 키예요.)

| 메서드·경로 | 하는 일 |
|---|---|
| `GET /api/admin/status` | 서버·NAS·도커 요약 + 연동 키 활성 여부(비밀 값은 `••••1234`처럼 마지막 4자리만). `?nas=0`이면 DSM 조회 생략(빠름) |
| `GET /api/admin/config` | 현재 설정 목록(비밀 값 마스킹) |
| `POST /api/admin/config` | `{"gemini_api_key": "...", "openrouter_api_key": "..."}` 처럼 보내면 `DATA_DIR/runtime_config.json`에 저장하고 **즉시** settings에 반영. 빈 문자열/`null`은 해제(환경변수 값으로 되돌림). 키가 새로 생기면 조건부 도구도 바로 켜짐 |
| `POST /api/admin/test` | `{"services": ["gemini", "openrouter", "naver_search", "naver_datalab", "kakao", "dsm", "docker", "tavily"]}` (생략 시 전체) 연결 테스트 결과 `{service, configured, ok, skipped, message, ms}` |
| `GET /api/admin/users` | 가족 계정 목록: 쓸 수 있는 권한(`perms`: 권한→설명), 기본 권한(`default_perms`), 저장된 사용자(`name`, `perms`, `active`, `created`, `devices`, `has_password`). `token`·`password_hash` 원문은 절대 내보내지 않음 |
| `POST /api/admin/users` | `{"name": "엄마", "password": "8자 이상(선택)", "perms": ["research", "memory"], "active": true, "devices": ["엄마 폰"]}` — 없는 이름이면 새로 만들고(비밀번호를 안 보내면 자동 생성해 `generated_password`로 이 응답에만 돌려줌), 있으면 보낸 항목만 수정. `active: false`는 삭제(로그인·토큰 차단), 다시 `active: true`로 켜면 기존 비밀번호 유지. `owner`(주인)는 만들거나 바꿀 수 없음(400) |
| `DELETE /api/admin/users/{name}` | 사용자 삭제(비활성화 + 접속 토큰 폐기). `POST /api/admin/users/delete`에 `{"name": "엄마"}`로도 가능. `owner` 삭제는 400 |
| `POST /api/admin/chat` | 웹/미니앱 AI 채팅. 본문 `{"message": "...", "session_id": "miniapp"(선택), "reset": false(선택), "user": "...(선택)"}` → 응답 `{"ok": true, "reply": "...", "model": "...", "engine": "gemini\|openrouter", "tools_used": [...], "elapsed_ms": 123}`. `reset: true` 이거나 `message` 가 `/초기화` 면 그 세션 기록을 지우고 안내 응답을 돌려줌. 권한은 기본 주인(`owner`), `user` 를 주면 그 사용자의 권한으로. 무료 모델(Gemini 우선 → OpenRouter 폴백)로 `app/agent.py` 에이전트 루프가 MCP 도구를 스스로 불러 답함. 대화 기록은 세션별 `admin_chat_log` 테이블에 최근 12턴·12시간만 넘기고 30일 보관. 실패 시 `{"ok": false, "error": "bad_request\|unknown_user\|busy\|timeout\|agent_error\|server_error", "message": "..."}` |
| `DELETE /api/admin/chat` | 세션 대화 초기화. `?session_id=miniapp` 또는 본문 `{"session_id": "..."}` (생략 시 `miniapp`) |

- 바꿀 수 있는 설정: `gemini_api_key` `gemini_model` `openrouter_api_key` `openrouter_model` `naver_client_id` `naver_client_secret` `naver_hub_id` `naver_hub_secret` `kakao_rest_key` `kakao_client_secret` `tavily_api_key` `dsm_url` `dsm_user` `dsm_password` `dsm_verify_ssl` `traccar_*`.
- 저장 파일(`runtime_config.json`)은 컨테이너의 `/data`에 있으니 재시작해도 유지돼요. 응답에는 비밀 값이 절대 평문으로 나가지 않고 `••••` + 마지막 4자리만 나가요.
- 화면(피클 미니앱)은 `fetch(주소 + '/api/admin/status', {headers: {'Authorization': 'Bearer ' + 토큰}})` 처럼 부르면 돼요. CORS는 `ADMIN_CORS_ORIGINS`로 제한할 수 있어요.

### 5-8-3. 가족용 PWA 웹 채팅 앱 (`/chat`) — 폰 홈 화면에 추가해서 쓰기
가족이 각자 계정으로 AI와 대화할 수 있는 모바일 웹앱이에요. 브라우저에서 `https://<내 주소>/chat` 을 열고, 폰 메뉴의 **‘홈 화면에 추가’**를 누르면 앱처럼(전체 화면) 열려요. (안드로이드 Chrome·아이폰 Safari 모두 지원, 서비스워커로 설치 조건 충족)

- **로그인**: `/notes` 와 같은 가족 계정 체계를 써요. 주인은 `OWNER_ID`/`OWNER_PASSWORD`, 가족은 주인에게 받은 아이디·비밀번호(또는 접속 토큰, `ADMIN_API_TOKEN` 은 주인으로 로그인). 로그인하면 `HttpOnly` 쿠키(`chat_session`, 30일)로 세션을 유지해요.
- **권한 격리**: 채팅은 **항상 로그인한 사람 자신의 권한**으로 `app/agent.py` 가 답해요(무료 모델 Gemini 우선 → OpenRouter 폴백, MCP 도구 자동 호출). 일반 가족 계정에는 주인 권한이나 `ADMIN_API_TOKEN` 이 어떤 응답에도 나가지 않아요. 대화 기록은 사람마다 `web:<아이디>` 세션으로 따로 저장돼요.
- **화면**: 큰 글씨 한국어 모바일 UI, 빠른 질문 버튼 4개, 답에 쓰인 도구 배지, 대화 초기화(🆕 새 대화), 로그아웃, ‘홈 화면에 추가’ 안내 배너.

| 메서드·경로 | 하는 일 |
|---|---|
| `GET /chat` | 채팅 페이지 (로그인 전에는 로그인 화면) |
| `GET /chat/manifest.json` | PWA 매니페스트 (`name`/`short_name`: `NAS AI`, `start_url`: `/chat`, `display`: `standalone`) |
| `GET /chat/icon.svg` | AI 로봇 아이콘 (매니페스트·apple-touch-icon) |
| `GET /chat/style.css` · `/chat/app.js` · `/chat/sw.js` | 화면 자산과 서비스워커 |
| `POST /api/chat/login` | `{"username": "엄마", "password": "..."}` 또는 `{"token": "..."}` → 세션 쿠키 발급, `{ok, user: {name, role, perms}}` |
| `GET /api/chat/me` | 지금 로그인한 사람 정보 (미로그인 401) |
| `POST /api/chat/logout` | 로그아웃 (세션·쿠키 삭제) |
| `GET /api/chat/history` | 내 최근 대화(화면 복원용) |
| `POST /api/chat/message` | `{"message": "..."}` → `{ok, reply, model, engine, tools_used, elapsed_ms, session_id}`. `{"reset": true}` 또는 `message: "/초기화"` 면 초기화 |
| `DELETE /api/chat/message` | 내 대화 기록 초기화 |

### 5-8. 네이버 블로그 댓글 (선택, 신중하게)
자동으로 여러 곳에 다는 기능은 **일부러 없습니다**. 네이버는 반복·대량 댓글을 스팸으로 보고 계정을 제한할 수 있어요. 대신 이렇게 동작합니다.
1. Claude가 글을 읽고 댓글 초안을 써서 보여줌 (`comment_preview`)
2. 사용자가 "좋아, 달아줘" 하면 그 한 건만 게시 (`comment_post`)
3. 하루 10개, 2분 간격, 같은 글 중복 금지, 링크 금지

켜는 법:
1. PC 크롬에서 네이버 로그인 → `F12` → **Application → Cookies → https://www.naver.com** → `NID_AUT`, `NID_SES` 값 복사
2. `.env`에 `ENABLE_COMMENTS=true`, `NAVER_COOKIES=NID_AUT=복사한값; NID_SES=복사한값`
3. 다시 시작 후 Claude에게 "네이버 로그인 상태 확인해줘"
쿠키는 비밀번호와 같으니 남에게 보여주지 마세요. 네이버에서 로그아웃하면 쿠키가 무효가 되니, 그때는 다시 복사해 넣으면 됩니다.

---

### 5-9. 카카오톡 채널 챗봇 (카톡에서 바로 물어보기)

가족이 각자 우리 카카오톡 채널과 1:1로 대화하면, 이 서버가 답해요. 서로의 대화는 안 보여요
(대화 기록은 NAS DB에 60일 보관 — 주인은 기술적으로 볼 수 있다는 점을 가족에게 알려 주세요).

- 주인(그리고 `claude` 권한을 준 사람): **Claude**(Anthropic API, 돈 듦)가 답해요. 한 달 추정 금액이
  `CLAUDE_MONTHLY_USD`(기본 5달러)를 넘으면 그달은 무료 AI로 바뀌어요.
- 다른 가족: **Gemini 무료 한도 → OpenRouter 무료 모델** 순서로 답해요.
- AI는 각자 권한에 맞는 도구만 써요 (검색·기억·가격 추적·노트 등). 결제·예약·관리 도구는 챗봇에서 못 써요.
- 기억(`memory_*`)과 노트(옵시디언)는 Claude 앱과 같은 곳이라 서로 이어져요. Claude 앱에서
  "카톡 챗봇이랑 한 얘기 보여줘"(`kakao_chat_history`)로 카톡 대화를 이어받을 수 있어요.

설정 순서
1. YAML 환경 변수에 `KAKAO_SKILL_SECRET`(아무 긴 무작위 글자) 추가. Claude를 쓰려면 `ANTHROPIC_API_KEY`도
   (선택: `ANTHROPIC_MODEL` 기본 `claude-opus-5-5`, `ANTHROPIC_EFFORT` 기본 `low`, `CLAUDE_MONTHLY_USD` 기본 5,
   `KAKAO_DAILY_LIMIT` 1인 하루 메시지 수, 기본 100). 다시 빌드.
2. 카카오비즈니스에서 카카오톡 채널을 만들고, 챗봇 관리자센터(카카오 i 오픈빌더)에서 봇을 만들어 채널과 연결.
3. 오픈빌더 **스킬** 추가: URL = `PUBLIC_URL/kakao/skill/<KAKAO_SKILL_SECRET>`.
4. **폴백 블록**(그리고 웰컴 블록)에 그 스킬을 연결하고 응답을 "스킬데이터 사용"으로. 블록 더보기(…)에서
   **콜백 설정**을 켜면 오래 걸리는 질문(최대 약 4분)도 답해요. 콜백이 꺼져 있으면 4초 넘는 답은
   카톡 '나와의 채팅'(카톡 알림 연결 시)이나 Claude 알림함으로 가요.
5. 배포 후, 각자 Claude 앱에서 "카톡 챗봇 연결해줘" → 나온 6자리 코드를 채널에 `연결 123456`으로 보내기.

채널에서 쓰는 말: `도움말`, `새 대화`(앞 얘기 잊기), `사용량`, `연결 끊기`.

## 6. 이렇게 물어보세요

- "30만원대 로봇청소기 물걸레 되는 거 추천해줘. 협찬글 빼고 실사용 후기 위주로"
- "로보락 S8 유튜브 리뷰 3개 찾아서 단점 위주로 요약해줘"
- "우리 집은 2인 가구고 고양이 키워. 기억해 둬" → 다음 가전 추천 때 자동 반영
- "지난번에 로봇청소기 알아본 거 뭐였지?"
- "이 상품 140만원 아래로 내려가면 알려줘"
- "NAS에서 '제주' 들어간 사진 폴더 찾아줘" / "방금 비교한 거 NAS에 저장해줘"
- "NAS 디스크 온도랑 용량 괜찮아?"
- "NAS 한눈에 보여줘" / "도커 컨테이너 상태 보여줘" / "naver-mcp 로그 보여줘"
- "traccar 컨테이너 재시작해줘" (허락한 뒤에만 실행)
- "스마트스토어 사입 후보 '무선마우스' 쇼핑 트렌드 보여줘"
- "제미니 한도 걸리면 오픈라우터 무료 모델로 대신 답해줘"
- "어제 다녀온 식당이랑 카페 정리해서 여행 일지로 써줘"
- "photo 폴더의 MobileBackup 사진을 연/월 폴더로 정리하는 계획 보여줘" / "중복 사진 찾아줘"
- "이 블로그 글에 댓글 하나 써줘 (달기 전에 보여줘)"

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| `/health`는 되는데 Claude가 연결 실패 | 주소가 `https://...:8443/mcp` 인지, `.env`의 `PUBLIC_URL`이 같은 주소(끝의 `/mcp` 뺀 것)인지 |
| 로그인 화면이 안 뜨고 바로 실패 | `OWNER_PASSWORD`와 `PUBLIC_URL`이 둘 다 있어야 로그인이 켜져요. 고친 뒤 컨테이너 다시 시작 |
| 로그인 후 "만료" 화면 | 15분 안에 로그인해야 해요. Claude에서 다시 연결 |
| 리서치가 중간에 끊김 | 역방향 프록시 시간 초과 300초 설정 |
| 네이버 결과가 이상하거나 비어 있음 | 네이버 API 키 설정 (키 없이 화면을 읽는 방식은 네이버 화면 개편 때 깨질 수 있어요) |
| 유튜브 자막을 못 가져옴 | 자막이 없는 영상이거나 유튜브가 잠시 막은 경우. 다른 영상으로 시도 |
| `nas_status` 로그인 실패 | 2단계 인증이 켜진 계정인지, administrators 그룹인지 확인 |
| 위치 기록이 비어 있음 | 휴대폰 Traccar Client 서비스가 켜져 있는지, 위치 권한 '항상', 배터리 최적화 제외, Traccar 웹에서 기기가 '온라인'인지 |
| 가게 이름이 엉뚱함 | 건물 안 GPS 오차로 옆 가게가 잡힐 수 있어요. 결과의 '근처' 후보를 함께 보세요 |
| 컨테이너가 시작 안 됨 | `docker-compose.yml`에 없는 공유 폴더를 연결했는지 확인 |
| 컨테이너가 자꾸 재시작 | Container Manager → 컨테이너 → 로그 확인, 메모리 3GB 제한 확인. `.env` 의 `MAX_BROWSER_PAGES` 를 2~3으로 낮춰 보세요 |
| 브라우저가 느리거나 페이지가 자주 막힘 | `USER_AGENT`(기본 Chrome/159)나 `PAGE_TIMEOUT_MS`(기본 20000)를 조절. 오래된 세션은 60초마다 자동 정리돼요 |
| Gemini가 모델을 못 찾음(404)·한도(429) | 잠시 뒤 다시 시도하고, 계속되면 `.env` 의 `GEMINI_MODEL` 을 `auto` 또는 `gemini-helium` 으로 두세요. `OPENROUTER_API_KEY`가 있으면 한도·장애 때 OpenRouter 무료 모델로 자동 대체돼요 |
| 관리 API가 503 | `.env` 의 `ADMIN_API_TOKEN` 이 비어 있어요. 넣고 컨테이너 다시 시작 |
| 도커 도구가 안 보임 | `DSM_URL/DSM_USER/DSM_PASSWORD` 설정과 administrators 권한, Container Manager 설치 여부 확인. 관리 API로 DSM 키를 넣어도 다시 빌드 없이 바로 켜져요 |
| 쇼핑 트렌드가 401/403 | `NAVER_CLIENT_ID/SECRET` 앱의 API 설정에서 '데이터랩(쇼핑인사이트)'을 켜야 해요 |

로그 보기: Container Manager → 컨테이너 → `naver-mcp` → 로그

## 환경변수 한눈에 보기

전체 예시와 설명은 [`.env.example`](.env.example)에 있어요. **필수는 `PUBLIC_URL`, `OWNER_ID`, `OWNER_PASSWORD` 뿐**이고 나머지는 비워 두면 그 기능만 꺼집니다.

| 묶음 | 환경변수 | 설명 |
|---|---|---|
| 로그인 | `PUBLIC_URL` `OWNER_ID` `OWNER_PASSWORD` `MCP_AUTH_TOKEN` | 바깥 주소, 주인 계정, 비밀 주소용 토큰(선택) |
| 관리 API | `ADMIN_API_TOKEN` `ADMIN_CORS_ORIGINS` | `/api/admin/...` Bearer 토큰(비우면 꺼짐), 허용 Origin(기본 비어 있음) |
| 서버 | `MCP_HOST` `MCP_PORT` `MCP_TRANSPORT` `DATA_DIR` `TZ` | 기본값 그대로 쓰면 돼요 (`DATA_DIR` 기본 `/data`) |
| 검색 | `NAVER_CLIENT_ID/SECRET` `NAVER_HUB_CLIENT_ID/SECRET` `TAVILY_API_KEY` `KAKAO_REST_KEY` | 네이버(개발자센터/API HUB), Tavily, 다음·카카오맵 |
| AI | `GEMINI_API_KEY` `GEMINI_MODEL` `OPENROUTER_API_KEY` `OPENROUTER_MODEL` | 제미니(기본 auto: Helium, pro: Carbon), OpenRouter 무료 모델 |
| 알림 | `TELEGRAM_BOT_TOKEN` `TELEGRAM_CHAT_ID` `NTFY_URL` `PRICE_CHECK_HOURS` `KAKAO_CLIENT_SECRET` | 텔레그램·ntfy·카톡 알림, 가격 확인 주기 |
| 카톡 챗봇 | `KAKAO_SKILL_SECRET` `KAKAO_DAILY_LIMIT` `ANTHROPIC_API_KEY` `ANTHROPIC_MODEL` `ANTHROPIC_EFFORT` `CLAUDE_MONTHLY_USD` | 카카오톡 채널 챗봇(스킬 서버)과 Claude 사용 한도 (선택) |
| NAS·저장 | `NAS_ROOT` `NAS_SAVE_DIR` `PHOTO_ROOT` `OBSIDIAN_DIR` | compose의 `volumes`와 이름을 맞춰요 |
| NAS 상태·위치 | `DSM_URL` `DSM_USER` `DSM_PASSWORD` `DSM_VERIFY_SSL` `TRACCAR_URL` `TRACCAR_USER` `TRACCAR_PASSWORD` `TRACCAR_TOKEN` | DSM 상태 조회, Traccar 위치 기록 |
| 브라우저 | `MAX_BROWSER_PAGES` `BROWSER_PATH` `PAGE_TIMEOUT_MS` `USER_AGENT` | 기본 4탭, 내장 Chromium, 20초, Chrome/159 |
| 댓글(기본 꺼짐) | `ENABLE_COMMENTS` `NAVER_COOKIES` `COMMENT_DAILY_LIMIT` `COMMENT_MIN_INTERVAL_SEC` | 승인 후 한 건씩 댓글 |
| 터널 | `CLOUDFLARE_TUNNEL_TOKEN` | compose의 cloudflared(선택) |

## 개발

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
playwright install chromium
python -m pytest
MCP_AUTH_TOKEN=dev python -m app.server   # http://localhost:8000/mcp/dev (로그인 없는 개발 모드)
```
`MCP_TRANSPORT=stdio` 로 실행하면 Claude 데스크톱 등에서 로컬 stdio 서버로도 쓸 수 있습니다.


## 보안 안내 (업데이트 시 확인)

- **인증 없이 HTTP로 열리지 않아요.** `OWNER_PASSWORD`+`PUBLIC_URL` 또는 `MCP_AUTH_TOKEN` 중 하나가 없으면 서버가 기동을 거부합니다. 로컬 테스트용으로만 `ALLOW_NO_AUTH=1` 을 쓰세요 (외부 공개 금지).
- **비밀 주소 방식(`/mcp/<토큰>`)은 폐지 예정이에요.** 토큰이 URL에 남아 프록시·브라우저 기록·로그에 노출됩니다. OAuth 로그인(아이디/비밀번호)이나 `Authorization: Bearer` 헤더 방식으로 옮겨 주세요.
- **관리 API CORS 기본값이 비어 있어요.** 미니앱 등 다른 Origin에서 불러야 하면 `ADMIN_CORS_ORIGINS` 에 허용할 Origin을 명시하세요 (`*` 는 권장하지 않아요).
- **역방향 프록시 뒤에서는 `TRUSTED_PROXIES`** 에 프록시 IP/CIDR를 넣어야 로그인 실패 제한이 실제 클라이언트 IP 기준으로 동작합니다. 안 넣으면 `X-Forwarded-For` 를 믿지 않아요. 시놀로지 DSM 역방향 프록시(대상 `localhost:8765`)라면 `.env` 에 `TRUSTED_PROXIES=127.0.0.1,172.16.0.0/12` 를 넣고 Container Manager에서 프로젝트를 다시 시작하세요 (도커 내부 대역만 믿어요. 집 공유기 대역 `192.168.x.x` 는 넣지 마세요).
- **컨테이너는 비root(uid 1000)로 실행돼요.** 공유 폴더 쓰기가 안 되면 폴더 권한을 주거나 compose에 `user: "0:0"` 을 임시로 넣으세요. 포트 바인딩은 `MCP_BIND=127.0.0.1` 로 프록시 경유만 허용하는 게 안전해요.
- **이미지 태그 고정:** `latest`+자동 pull 대신 `:sha-<커밋>` 같은 고정 태그를 쓰면 검증 안 된 업데이트가 바로 반영되지 않아요.
- **DSM 인증서 지문 고정:** `DSM_CERT_FINGERPRINT`(sha256) 를 넣으면 DSM 인증서가 바뀔 때 접속을 거부합니다. DSM 전용 읽기 계정 사용을 권장해요.
- **사용자별 일일 쿼터:** 가족 계정의 Gemini/OpenRouter/research 호출은 `QUOTA_GEMINI_DAILY`·`QUOTA_OPENROUTER_DAILY`·`QUOTA_RESEARCH_DAILY` 로 제한할 수 있어요 (0=무제한, 주인은 무제한).
