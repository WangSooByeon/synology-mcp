# n8n에서 A2A로 일 맡기기

n8n 워크플로우가 synology-mcp(family-ai)에 A2A로 작업을 맡기고 결과를 받는 방법입니다.
바로 쓸 수 있는 워크플로우는 [`examples/n8n-a2a-workflow.json`](../examples/n8n-a2a-workflow.json) 을 n8n에 import 하세요.

## 1. A2A 토큰 발급 (관리자, 한 번만)

n8n 전용 토큰을 따로 발급합니다. 관리자 토큰(`ADMIN_API_TOKEN`)이 필요합니다.
토큰 값은 아래 예시에 넣지 말고, 발급 직후 n8n 자격증명에만 저장하세요.

```bash
curl -X POST https://<서버주소>/api/admin/a2a-tokens \
  -H "Authorization: Bearer <ADMIN_API_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"name": "n8n-1", "agent": "n8n", "expires_days": 365}'
```

- 응답의 평문 토큰은 **발급 직후 한 번만** 표시됩니다. 서버에는 해시만 저장됩니다.
- `expires_days`는 선택입니다. 생략하면 만료 없음, 넣으면 1~3650 사이 숫자여야 합니다.
- 폐기: `POST /api/admin/a2a-tokens/revoke` 또는 `DELETE /api/admin/a2a-tokens/{id}` (관리자 인증 필요).
- 이 토큰의 작업은 읽기 전용(research 권한)으로 실행되며, 쓰기 도구는 차단됩니다.

## 2. n8n 자격증명 만들기

n8n에서 **Header Auth** 자격증명을 새로 만듭니다.

- Name: `Authorization`
- Value: `Bearer <발급받은 A2A 토큰>`

워크플로우 JSON에는 토큰이 들어 있지 않으니, import 후 HTTP Request 노드 두 곳에 이 자격증명을 연결하세요.
서버 주소도 노드의 URL에서 본인 주소로 바꾸세요 (`https://<서버주소>/a2a`).

## 3. 작업 맡기기 — message/send

HTTP Request 노드: `POST https://<서버주소>/a2a`, 본문 JSON:

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "message/send",
  "params": {
    "message": {
      "role": "user",
      "parts": [{ "kind": "text", "text": "오늘 날씨와 뉴스 요약해줘" }]
    }
  }
}
```

응답 `result.id`가 작업 ID, `result.status.state`는 처음에 `submitted`/`working`입니다.

## 4. 결과 받기 — tasks/get 폴링

Wait 노드로 몇 초 기다린 뒤 HTTP Request 노드로 조회합니다.

```json
{
  "jsonrpc": "2.0",
  "id": 2,
  "method": "tasks/get",
  "params": { "id": "<작업 ID>" }
}
```

- `result.status.state`가 `completed`면 끝. 결과 텍스트는 `result.artifacts[0].parts[0].text`에 있습니다.
- `submitted`/`working`일 때만 Wait → tasks/get를 반복하세요. `completed`/`failed`/`canceled` 등 종료 상태에서는 반복을 멈춰야 합니다. 그렇지 않으면 실패한 작업을 무한히 조회하게 됩니다.
- 예제 워크플로우는 이를 두 개의 IF로 구성했습니다: ① 진행 중(`submitted`/`working`)인가 → 아니면 종료, ② 폴링 **최대 24회**(5초 간격, 약 120초) 미만인가 → 아니면 시간 초과(`timed_out: true`)로 종료. 횟수는 Code 노드가 세어 `attempt`로 넘깁니다.
- `failed`면 `result.status.message.parts[0].text`에 오류 사유가 있습니다. 예제 워크플로우는 종료 시 `state`/`result_text`/`error_text`/`attempts`/`timed_out`를 꺼내 줍니다.
- HTTP Request 본문은 `={{ JSON.stringify({ ... }) }}` 표현식으로 쓰세요. 질문 문구에 따옴표·줄바꿈이 있어도 JSON이 깨지지 않습니다.
- 취소는 `tasks/cancel` (params에 작업 ID).

## 주의

- 토큰을 워크플로우 JSON, 깃, 게시판에 올리지 마세요. n8n 자격증명에만 저장하세요.
- 결제·삭제·외부 발송 같은 작업은 A2A로 맡겨도 자동 실행되지 않습니다(읽기 전용).
- 서버 명함(Agent Card)은 `GET https://<서버주소>/.well-known/agent-card.json` 에서 확인할 수 있습니다.
