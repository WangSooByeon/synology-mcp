"""examples/n8n-github-watch.json 검사: 형식, 비밀값 부재, 신규 필터 로직(Node로 실제 실행)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "examples" / "n8n-github-watch.json"
DOC = ROOT / "docs" / "n8n-github-watch.md"
SETUP, FETCH, FILTER, SEND, COMMIT = (
    "감시 대상 저장소",
    "GitHub PR·댓글 조회",
    "신규만 골라내기",
    "텔레그램 알림",
    "기준 ID 저장",
)
A, B = "me/alpha", "me/beta"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node 없음")

# n8n Code 노드가 주는 $input, $(), $getWorkflowStaticData 만 흉내 냅니다.
# 실제 n8n처럼 $input 항목의 pairedItem은 자기 순번으로 바뀌고, 원래 짝은 itemMatching()으로만 알 수 있습니다.
HARNESS = """
const { code, store, input, nodes } = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const own = input.map((item, i) => ({ ...item, pairedItem: { item: i } }));
const node = (items) => ({ all: () => items, itemMatching: (i) => items[input[i].pairedItem.item] });
try {
  const run = new Function('$input', '$', '$getWorkflowStaticData', code);
  const items = run({ all: () => own }, (name) => node(nodes[name]), () => store);
  process.stdout.write(JSON.stringify({ items, store }));
} catch (e) {
  process.stdout.write(JSON.stringify({ error: e.message }));
}
"""


def _template():
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def _node(name):
    return next(n for n in _template()["nodes"] if n["name"] == name)


def _run_code(name, store, items=(), nodes=None, repos=(A,)):
    code = _node(name)["parameters"]["jsCode"]
    if name == SETUP and repos is not None:
        code, count = re.subn(r"const REPOS = \[.*?\];", lambda _: f"const REPOS = {json.dumps(repos)};", code, flags=re.S)
        assert count == 1
    payload = json.dumps({"code": code, "store": store, "input": list(items), "nodes": nodes or {}})
    done = subprocess.run(
        ["node", "-e", HARNESS], input=payload, capture_output=True, encoding="utf-8", timeout=30, check=True
    )
    return json.loads(done.stdout)


def _run(store, pages=None, repos=(A,), send_fails=()):
    """워크플로우 한 번 실행. pages: {(저장소, 종류): [페이지, ...] 또는 'error'}, 없으면 빈 목록."""
    result = _run_code(SETUP, store, repos=repos)
    streams, store = result["items"], result["store"]
    responses = []
    for i, item in enumerate(streams):
        got = (pages or {}).get((item["json"]["repo"], item["json"]["kind"]), [[]])
        if got == "error":
            got = [None]
        for body in got:
            data = {"error": {"message": "404"}} if body is None else {"statusCode": 200, "body": body}
            responses.append({"json": data, "pairedItem": {"item": i}})
    result = _run_code(FILTER, store, responses, {SETUP: streams})
    messages, store = result["items"], result["store"]
    if messages:  # 0건이면 n8n은 뒤 노드를 실행하지 않습니다.
        sent = [
            {"json": {"error": "x"} if i in send_fails else {"ok": True}, "pairedItem": {"item": i}}
            for i in range(len(messages))
        ]
        store = _run_code(COMMIT, store, sent, {FILTER: messages})["store"]
    return [m["json"] for m in messages], store


def _pr(number, title="제목", body="본문"):
    url = f"https://github.com/{A}/pull/{number}"
    return {"id": number + 9000, "number": number, "title": title, "body": body, "html_url": url, "user": {"login": "kim"}}


def _comment(cid, body="댓글", where="pull/1"):
    return {"id": cid, "body": body, "html_url": f"https://github.com/{A}/{where}#c{cid}", "user": {"login": "lee"}}


# ---------- 템플릿 형식 ----------


def test_template_structure():
    wf = _template()
    names = [n["name"] for n in wf["nodes"]]
    assert len(names) == len(set(names))
    assert wf["nodes"][0]["type"] == "n8n-nodes-base.scheduleTrigger"
    assert 15 <= wf["nodes"][0]["parameters"]["rule"]["interval"][0]["minutesInterval"] <= 30
    links = {src: [t["node"] for out in c["main"] for t in out] for src, c in wf["connections"].items()}
    assert links == {a: [b] for a, b in zip(names, names[1:])}
    assert names[1:] == [SETUP, FETCH, FILTER, SEND, COMMIT]


def test_one_failure_does_not_stop_the_rest():
    assert _node(FETCH)["onError"] == "continueRegularOutput"
    assert _node(SEND)["onError"] == "continueRegularOutput"
    # 켜면 이미 보낸 알림까지 다시 보낼 수 있습니다.
    assert not _node(SEND).get("retryOnFail")


def test_no_secrets_or_personal_values():
    wf = _template()
    for node in wf["nodes"]:
        for cred in node.get("credentials", {}).values():
            assert cred["id"] is None
    assert _node(FETCH)["parameters"]["genericAuthType"] == "httpHeaderAuth"
    assert _node(SEND)["parameters"]["chatId"] == "YOUR-CHAT-ID"
    headers = {h["name"].lower() for h in _node(FETCH)["parameters"]["headerParameters"]["parameters"]}
    assert "authorization" not in headers
    allowed_hosts = {"api.github.com", "github.com", "docs.github.com", "docs.n8n.io", "api.telegram.org"}
    for path in (TEMPLATE, DOC):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}", text)
        assert not re.search(r"\b\d{8,10}:[A-Za-z0-9_-]{30,}", text)  # 텔레그램 봇 토큰
        assert not re.search(r"-100\d{8,}", text)  # 텔레그램 그룹 ID
        hosts = set(re.findall(r"https?://([A-Za-z0-9.-]+)", text.replace("\\.", ".")))
        assert hosts <= allowed_hosts


# ---------- 로직 ----------


@needs_node
def test_placeholder_repo_gives_clear_error():
    assert "YOUR-GITHUB-ID" in _run_code(SETUP, {}, repos=None)["error"]
    assert "형식" in _run_code(SETUP, {}, repos=["https://github.com/me/alpha"])["error"]


@needs_node
def test_first_run_saves_baseline_only_then_reports_new():
    pages = {(A, "pull"): [[_pr(2), _pr(1)]], (A, "issue_comment"): [[_comment(50)]]}
    messages, store = _run({}, pages)
    assert messages == []
    assert store["lastIds"] == {f"{A}|pull": 2, f"{A}|issue_comment": 50, f"{A}|review_comment": 0}

    messages, store = _run(store, pages)  # 신규 없음
    assert messages == []

    pages[(A, "pull")] = [[_pr(3), _pr(2), _pr(1)]]
    pages[(A, "review_comment")] = [[{**_comment(7), "path": "app/x.py"}]]  # 0건이던 종류의 첫 글
    messages, store = _run(store, pages)
    assert [(m["key"], m["id"]) for m in messages] == [(f"{A}|pull", 3), (f"{A}|review_comment", 7)]
    assert "app/x.py" in messages[1]["text"]
    assert _run(store, pages)[0] == []


@needs_node
def test_added_repo_starts_from_baseline_and_removed_repo_is_forgotten():
    _, store = _run({}, {(A, "pull"): [[_pr(1)]]})
    pages = {(A, "pull"): [[_pr(2), _pr(1)]], (B, "pull"): [[_pr(9), _pr(8)]]}
    messages, store = _run(store, pages, repos=(A, B))
    assert [m["id"] for m in messages] == [2]
    assert store["lastIds"][f"{B}|pull"] == 9
    _, store = _run(store, pages, repos=(A,))
    assert not [k for k in store["lastIds"] if k.startswith(B)]


@needs_node
def test_fetch_failure_keeps_baseline_and_other_repos_continue():
    _, store = _run({}, {(A, "pull"): [[_pr(1)]], (B, "pull"): [[_pr(1)]]}, repos=(A, B))
    # 첫 페이지는 성공하고 둘째 페이지가 실패한 경우도 실패로 봅니다.
    pages = {(A, "pull"): [[_pr(5)], None], (B, "pull"): [[_pr(2)]]}
    messages, store = _run(store, pages, repos=(A, B))
    assert [m["key"] for m in messages] == [f"{B}|pull"]
    assert store["lastIds"][f"{A}|pull"] == 1
    assert messages[0]["text"].count(B) == 1  # 페이지 수가 달라도 저장소 짝이 어긋나지 않음
    messages, store = _run(store, {(A, "pull"): [[_pr(5), _pr(1)]]}, repos=(A, B))
    assert [m["id"] for m in messages] == [5]
    assert store["failures"] == {}


@needs_node
def test_first_run_failure_is_not_a_baseline():
    _, store = _run({}, {(A, "pull"): "error"})
    assert f"{A}|pull" not in store["lastIds"]
    messages, store = _run(store, {(A, "pull"): [[_pr(4)]]})
    assert messages == [] and store["lastIds"][f"{A}|pull"] == 4


@needs_node
def test_repeated_failure_notified_once():
    store, counts = {}, []
    for _ in range(5):
        messages, store = _run(store, {(A, "pull"): "error"})
        counts.append(len(messages))
    assert counts == [0, 0, 1, 0, 0]


@needs_node
def test_more_than_one_page_and_message_cap_lose_nothing():
    _, store = _run({}, {(A, "pull"): [[_pr(1)]]})
    everything = [_pr(n) for n in range(130, 0, -1)]
    pages = {(A, "pull"): [everything[:100], everything[99:]]}  # 한 건은 두 페이지에 겹침
    seen = []
    for _ in range(8):
        messages, store = _run(store, pages)
        assert len(messages) <= 20
        seen += [m["id"] for m in messages]
    assert seen == list(range(2, 131))


@needs_node
def test_too_many_to_fetch_is_reported():
    _, store = _run({}, {(A, "pull"): [[_pr(1)]]})
    messages, _ = _run(store, {(A, "pull"): [[_pr(n) for n in range(300, 200, -1)]]})
    assert "너무 많아" in messages[0]["text"]


@needs_node
def test_send_failure_is_retried_next_time():
    _, store = _run({}, {(A, "pull"): [[_pr(1)]]})
    pages = {(A, "pull"): [[_pr(4), _pr(3), _pr(2), _pr(1)]]}
    _, store = _run(store, pages, send_fails={1})
    assert store["lastIds"][f"{A}|pull"] == 2
    messages, _ = _run(store, pages)
    assert [m["id"] for m in messages] == [3, 4]


@needs_node
def test_plain_issue_comments_are_skipped():
    _, store = _run({}, {})
    messages, store = _run(store, {(A, "issue_comment"): [[_comment(5, where="issues/3")]]})
    assert messages == [] and store["lastIds"][f"{A}|issue_comment"] == 5


@needs_node
def test_untrusted_text_is_escaped_and_limited():
    _, store = _run({}, {})
    evil = '</b><a href="https://evil.example">클릭</a> & @everyone \u202e' + "😀" * 5000
    row = {**_pr(1, title="<b>" * 500, body=evil), "html_url": 'https://github.com/x"onclick='}
    messages, _ = _run(store, {(A, "pull"): [[row]]})
    text = messages[0]["text"]
    assert set(re.findall(r"<[^>]*>", text)) == {"<b>", "</b>"}
    assert "&lt;a href=&quot;" in text and "&amp;" in text
    assert "@everyone" not in text and "\u202e" not in text
    assert len(re.sub(r"&\w+;", "x", text).encode("utf-16-le")) // 2 < 4096
    text.encode("utf-8")  # 이모지가 반으로 잘리지 않았는지

    row = {**_pr(2), "body": None, "user": None}  # 본문 없음, 탈퇴한 계정
    messages, _ = _run(store, {(A, "pull"): [[row]]})
    assert "(알 수 없음)" in messages[0]["text"] and "null" not in messages[0]["text"]
