import asyncio
import hashlib

import httpx
import pytest

from app import downloads, nasfiles

DATA = b"ubuntu-iso-bytes" * 1000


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
