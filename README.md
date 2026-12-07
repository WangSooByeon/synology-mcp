# 네이버·웹 리서치 MCP 서버 (시놀로지 NAS용)

Claude나 Gemini가 **네이버 블로그·쇼핑·웹을 직접 검색하고 글 본문까지 읽은 뒤**, 협찬글과 중복을 걸러내고 출처를 달아 답하게 해 주는 MCP 서버입니다. 시놀로지 NAS의 Container Manager(도커)에서 돌리고, 폰의 Claude 앱에서도 쓸 수 있습니다.

## 들어 있는 도구

| 도구 | 하는 일 |
|---|---|
| `research` | 핵심 기능. 네이버 블로그 + 웹(+ 상품 모드면 쇼핑 최저가, 카페) 검색 → 상위 글 본문 수집 → 협찬 표기 글/중복 제외 → 출처 번호 붙인 자료로 정리 |
| `naver_search` | 네이버 블로그/쇼핑/웹문서/뉴스/카페/지식iN 검색 목록 |
| `web_search` | 일반 웹 검색 (DuckDuckGo) |
| `read_page` | 페이지 본문만 깔끔하게 추출 (네이버 블로그 iframe 처리, 필요하면 헤드리스 브라우저 사용) |

협찬 판별은 "소정의 원고료", "제품을 제공받아", "쿠팡 파트너스", "체험단" 같은 표기를 찾아서 합니다. "내돈내산" 표기는 반대로 표시해 줍니다.

---

## 1. 준비물

### 1-1. 접속 비밀 키 만들기 (필수)
외부에서 아무나 쓰지 못하게 주소에 넣는 비밀 키입니다. NAS에 SSH로 접속하거나 PC 터미널에서:

```bash
openssl rand -hex 24
```
나온 48자리 문자열을 메모해 두세요. (터미널이 어렵다면 비밀번호 생성기로 영문+숫자 40자 이상 만들어도 됩니다.)

### 1-2. 네이버 검색 API 키 (선택, 강력 추천)
없어도 동작하지만, 있으면 **쇼핑 최저가 비교**가 되고 검색이 훨씬 안정적입니다. 무료(하루 25,000회).

1. https://developers.naver.com/apps/#/register 접속, 네이버 로그인
2. 애플리케이션 이름 아무거나, **사용 API: 검색** 선택
3. 환경: WEB 설정, URL은 `http://localhost` 입력 후 등록
4. 나오는 **Client ID / Client Secret** 메모

---

## 2. NAS에 설치 (Container Manager)

1. **File Station**에서 `docker/naver-mcp` 폴더를 만듭니다.
2. 이 저장소의 `.env.example` 내용을 복사해 그 폴더에 `.env` 파일로 저장하고 값을 채웁니다.
   ```
   MCP_AUTH_TOKEN=1-1에서 만든 비밀키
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

1. **제어판 → 외부 액세스 → DDNS → 추가**: 서비스 제공업체 `Synology`, 호스트 이름 예: `arari.synology.me`
   ("Let's Encrypt 인증서 받기" 체크하면 인증서도 자동 발급)
2. **제어판 → 로그인 포털 → 고급 → 역방향 프록시 → 생성**
   - 소스: 프로토콜 `HTTPS`, 호스트 이름 `arari.synology.me`, 포트 `8443`
   - 대상: 프로토콜 `HTTP`, 호스트 이름 `localhost`, 포트 `8765`
   - **고급 설정 → 시간 초과**: 연결/전송/응답 시간 초과를 모두 `300`초로 (리서치는 30초~1분 걸릴 수 있어요)
3. **공유기 포트포워딩**: 외부 `8443` → NAS IP의 `8443`
4. 확인: 폰 LTE에서 `https://arari.synology.me:8443/health` 가 열리면 성공.

최종 MCP 주소는:
```
https://arari.synology.me:8443/mcp/<비밀키>
```

> 공유기 포트포워딩을 못 하는 환경이면 `docker-compose.yml` 아래쪽의 Cloudflare Tunnel 부분을 쓰세요 (Cloudflare 계정과 도메인 필요).

---

## 4. Claude / Gemini에 연결

### Claude (웹·데스크톱·폰 앱 모두)
1. PC 브라우저에서 claude.ai → **설정 → 커넥터 → 커스텀 커넥터 추가**
2. 이름 `네이버 리서치`, URL에 위 최종 MCP 주소 입력 → 추가
3. 끝. 같은 계정이면 **폰의 Claude 앱에서도 자동으로** 쓸 수 있어요. 대화창의 도구 메뉴에서 켜져 있는지 확인하세요.

### Gemini
- **Gemini 앱/웹**: gemini.google.com → 설정 → 연결된 앱 → 맞춤 앱 추가 → 위 주소 입력.
  ⚠️ 2026년 12월 기준 이 기능은 **미국 거주 개인 계정만** 열려 있어 한국 계정에서는 메뉴가 안 보일 수 있습니다.
- **Gemini CLI (PC)**: `~/.gemini/settings.json`
  ```json
  {
    "mcpServers": {
      "naver": {
        "httpUrl": "https://arari.synology.me:8443/mcp",
        "headers": { "Authorization": "Bearer <비밀키>" }
      }
    }
  }
  ```

---

## 5. 이렇게 물어보세요

- "30만원대 로봇청소기 물걸레 되는 거 추천해줘. 협찬글 빼고 실사용 후기 위주로"
- "에어프라이어 5리터 vs 7리터, 2인 가구에 뭐가 나아? 네이버 후기 기준으로"
- "이 블로그 글 요약해줘: https://blog.naver.com/..."
- "제주도 2박3일 아이랑 갈만한 실내 코스, 최근 후기로 정리해줘"

---

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| `/health`는 되는데 Claude가 연결 실패 | 주소 끝의 비밀키 오타, `https://` 인지, 포트 `8443` 포함했는지 |
| 리서치가 중간에 끊김 | 역방향 프록시 시간 초과 300초 설정 |
| 네이버 결과가 이상하거나 비어 있음 | 네이버 API 키 설정 (키 없이 화면을 읽는 방식은 네이버 화면 개편 때 깨질 수 있어요) |
| 컨테이너가 자꾸 재시작 | Container Manager → 컨테이너 → 로그 확인, 메모리 3GB 제한 확인 |

로그 보기: Container Manager → 컨테이너 → `naver-mcp` → 로그

## 개발

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pytest
playwright install chromium
python -m pytest
MCP_AUTH_TOKEN=dev python -m app.server   # http://localhost:8000/mcp/dev
```
`MCP_TRANSPORT=stdio` 로 실행하면 Claude 데스크톱 등에서 로컬 stdio 서버로도 쓸 수 있습니다.

## 로드맵
- [ ] 네이버 블로그 댓글 쓰기 (초안을 먼저 보여주고 승인한 것만 게시)
- [ ] DSM File Station / 시스템 정보 도구
