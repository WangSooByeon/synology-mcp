import asyncio
import hashlib
import time

import httpx
import pytest

from app import downloads, nasfiles, urlguard

DATA = b"ubuntu-iso-bytes" * 1000
_REAL_CHECK_PUBLIC = downloads._check_public


@pytest.fixture
def nas(tmp_path, setting, monkeypatch):
    root = tmp_path / "nas"
    (root / "pub").mkdir(parents=True)
    setting(nas_root=str(root), nas_save_dir=str(root / "MCP"))
    monkeypatch.setattr(downloads, "_check_public", lambda url: None)
    return root


def _client(status=200):
    def handler(req):
        return httpx.Response(status, content=DATA, headers={"content-length": str(len(DATA))})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _run(url, folder, **kw):
    async def go():
        job = await downloads.start(url, folder, client=_client(kw.pop("status", 200)), **kw)
        await job.task
        return job

    return asyncio.run(go())


def test_download_to_new_folder(nas):
    job = _run("https://example.com/x/ubuntu-26.04.1-desktop-amd64.iso", "/pub/우분투",
               sha256=hashlib.sha256(DATA).hexdigest())
    assert job.state == "완료", job.error
    f = nas / "pub" / "우분투" / "ubuntu-26.04.1-desktop-amd64.iso"
    assert f.read_bytes() == DATA
    assert "완료" in downloads.fmt(job) and "/pub/우분투/" in downloads.fmt(job)
    # 같은 이름이면 번호를 붙인다
    job2 = _run("https://example.com/x/ubuntu-26.04.1-desktop-amd64.iso", "/pub/우분투")
    assert job2.target.name == "ubuntu-26.04.1-desktop-amd64 (2).iso"


def test_bad_checksum_and_http_error(nas):
    job = _run("https://example.com/a.iso", "/pub/u", sha256="0" * 64)
    assert job.state == "실패" and "체크섬" in job.error
    assert (nas / "pub" / "u" / "a.iso.bad").exists() and not (nas / "pub" / "u" / "a.iso").exists()
    job = _run("https://example.com/b.iso", "/pub/u", status=404)
    assert job.state == "실패" and not list((nas / "pub" / "u").glob("b.iso*"))


def test_rejects_unsafe(nas, monkeypatch):
    with pytest.raises(nasfiles.NasError):
        _run("https://example.com/a.iso", "../../etc")
    with pytest.raises(nasfiles.NasError):
        _run("https://example.com/a.iso", "/")
    monkeypatch.undo()
    with pytest.raises(nasfiles.NasError):
        downloads._check_public("http://127.0.0.1/a.iso")
    with pytest.raises(nasfiles.NasError):
        downloads._check_public("file:///etc/passwd")


# ---- 보안/자원 제한 회귀 테스트 ----

def test_redirect_to_private_blocked(nas, monkeypatch):
    monkeypatch.setattr(downloads, "_check_public", _REAL_CHECK_PUBLIC)
    real = urlguard.host_blocked
    monkeypatch.setattr(urlguard, "host_blocked", lambda h: False if h == "example.com" else real(h))
    called = []

    def handler(req):
        called.append(str(req.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1:5000/evil.iso"})

    async def go():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        job = await downloads.start("https://example.com/a.iso", "/pub/u", client=client)
        await job.task
        return job

    job = asyncio.run(go())
    assert job.state == "실패" and "집 안 네트워크" in job.error
    assert called == ["https://example.com/a.iso"]  # 사설망으로는 요청이 안 감
    assert not list((nas / "pub" / "u").glob("a.iso*"))


def test_size_cap_declared_and_streaming(nas, monkeypatch):
    monkeypatch.setenv("DOWNLOAD_MAX_BYTES", "1000")
    job = _run("https://example.com/big.iso", "/pub/u")  # content-length가 상한 초과
    assert job.state == "실패" and "너무 커요" in job.error
    assert not list((nas / "pub" / "u").glob("big.iso*"))

    class Stream(httpx.AsyncByteStream):  # 길이 없이 흘려보내도 스트리밍 중 중단
        async def __aiter__(self):
            yield b"x" * 600
            yield b"y" * 600

    async def go():
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=Stream())))
        job = await downloads.start("https://example.com/big2.iso", "/pub/u", client=client)
        await job.task
        return job

    job = asyncio.run(go())
    assert job.state == "실패" and "너무 커서 중단" in job.error
    assert not list((nas / "pub" / "u").glob("big2.iso*"))


def test_max_bytes_env_parse(monkeypatch):
    monkeypatch.delenv("DOWNLOAD_MAX_BYTES", raising=False)
    assert downloads._max_bytes() == downloads.DEFAULT_MAX_BYTES
    monkeypatch.setenv("DOWNLOAD_MAX_BYTES", "12345")
    assert downloads._max_bytes() == 12345
    monkeypatch.setenv("DOWNLOAD_MAX_BYTES", "엉망")
    assert downloads._max_bytes() == downloads.DEFAULT_MAX_BYTES


def test_disk_space_checks(nas, monkeypatch):
    monkeypatch.setattr(downloads, "_free_bytes", lambda p: 0)
    with pytest.raises(nasfiles.NasError, match="여유"):
        _run("https://example.com/a.iso", "/pub/u")
    # 시작은 되지만 파일 크기보다 여유가 적으면 받기 전에 실패
    monkeypatch.setattr(downloads, "_free_bytes", lambda p: downloads.DISK_RESERVE_BYTES + 100)
    job = _run("https://example.com/a.iso", "/pub/u")
    assert job.state == "실패" and "여유" in job.error
    assert not list((nas / "pub" / "u").glob("a.iso*"))


def test_concurrent_limit_and_cancel(nas, monkeypatch):
    monkeypatch.setattr(downloads, "MAX_CONCURRENT", 1)

    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"x" * (1024 * 1024)
            await asyncio.sleep(3600)
            yield b"y"

    async def go():
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=Slow())))
        job = await downloads.start("https://example.com/slow.iso", "/pub/u", client=client)
        for _ in range(100):
            if job.done:
                break
            await asyncio.sleep(0.01)
        assert job.state == "받는 중" and job.done == 1024 * 1024
        with pytest.raises(nasfiles.NasError, match="받는 파일이 1개"):
            await downloads.start("https://example.com/other.iso", "/pub/u", client=_client())
        assert await downloads.cancel(job.id) is True
        assert job.state == "취소" and "취소" in downloads.fmt(job)
        assert not list((nas / "pub" / "u").glob("slow.iso*"))  # .part도 지워짐
        assert await downloads.cancel(job.id) is False  # 이미 끝남
        assert await downloads.cancel(999999) is False  # 없는 작업
        # 자리가 비었으니 새 다운로드 가능
        job2 = await downloads.start("https://example.com/ok.iso", "/pub/u", client=_client())
        await job2.task
        assert job2.state == "완료"

    asyncio.run(go())


def test_cleanup_old_jobs(nas, monkeypatch):
    saved = dict(downloads._jobs)
    now = time.time()
    try:
        downloads._jobs.clear()

        def fake(jid, state, finished):
            downloads._jobs[jid] = downloads.Job(
                id=jid, url="https://example.com/x", target=nas / "pub" / f"{jid}.iso",
                state=state, started=now - 30 * 24 * 3600, finished=finished)

        fake(1, "완료", now - 8 * 24 * 3600)   # 7일 지남 → 정리
        fake(2, "실패", now - 3600)            # 최근 → 유지
        fake(3, "받는 중", 0)                  # 진행 중 → 유지
        assert downloads._cleanup_jobs(now) == 1
        assert set(downloads._jobs) == {2, 3}

        # 개수 상한: 끝난 것 중 오래된 것부터 정리, 진행 중은 유지
        monkeypatch.setattr(downloads, "MAX_JOBS_KEPT", 2)
        fake(4, "완료", now - 1800)
        fake(5, "완료", now - 60)
        downloads._cleanup_jobs(now)
        assert set(downloads._jobs) == {3, 5}
    finally:
        downloads._jobs.clear()
        downloads._jobs.update(saved)
