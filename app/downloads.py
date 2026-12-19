"""인터넷 파일(ISO, 설치 프로그램 등)을 NAS 폴더로 바로 내려받기.

- 쓰기 가능하게 연결한 폴더(docker-compose 의 volumes, :ro 없이) 안에만 저장한다.
- 받는 동안은 "이름.part" 로 쓰고, 다 받으면 이름을 바꾼다. 같은 이름이 있으면 덮어쓰지 않는다.
- 집 안 네트워크 주소(사설 IP, localhost)로는 요청하지 않는다.
- sha256 을 주면 다 받은 뒤 확인하고, 다르면 ".bad" 로 남긴다.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import re
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from . import nasfiles
from .nasfiles import NasError

log = logging.getLogger(__name__)

_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
CHUNK = 1024 * 1024


@dataclass
class Job:
    id: int
    url: str
    target: Path
    sha256: str = ""
    state: str = "대기"  # 대기 / 받는 중 / 완료 / 실패
    done: int = 0
    total: int = 0
    error: str = ""
    started: float = field(default_factory=time.time)
    finished: float = 0.0
    task: asyncio.Task | None = None


_jobs: dict[int, Job] = {}
_next_id = 1


def _check_public(url: str) -> None:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise NasError("http(s):// 로 시작하는 주소만 받을 수 있어요.")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except socket.gaierror as e:
        raise NasError(f"주소를 찾을 수 없어요: {u.hostname}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise NasError("집 안 네트워크 주소로는 받을 수 없어요.")


def _filename(url: str, filename: str) -> str:
    name = filename.strip() or unquote(Path(urlparse(url).path).name)
    name = _BAD.sub("_", name).strip(" .")
    if not name:
        raise NasError("파일 이름을 알 수 없어요. filename 을 정해 주세요.")
    return name


def _target(folder: str, name: str) -> Path:
    d = nasfiles.safe_path(folder)
    if d == nasfiles.root():
        raise NasError("최상위가 아니라 공유 폴더 안을 정해 주세요 (예: /pub/우분투).")
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise NasError(f"폴더를 만들 수 없어요 ({folder}): {e}") from e
    if not os.access(d, os.W_OK):
        raise NasError(f"{folder} 는 읽기 전용이에요. docker-compose 에서 :ro 없이 연결해야 해요.")
    t = d / name
    stem, suf, n = t.stem, t.suffix, 1
    while t.exists() or t.with_name(t.name + ".part").exists():
        n += 1
        t = d / f"{stem} ({n}){suf}"
    return t


async def _run(job: Job, client: httpx.AsyncClient | None = None) -> None:
    part = job.target.with_name(job.target.name + ".part")
    h = hashlib.sha256()
    own = client is None
    if client is None:
        async def _hop(req: httpx.Request) -> None:  # 리다이렉트 한 단계마다 집 안 주소인지 확인
            await asyncio.to_thread(_check_public, str(req.url))

        client = httpx.AsyncClient(
            follow_redirects=True, timeout=httpx.Timeout(60, connect=20), event_hooks={"request": [_hop]}
        )
    try:
        job.state = "받는 중"
        async with client.stream("GET", job.url) as r:
            r.raise_for_status()
            job.total = int(r.headers.get("content-length") or 0)
            with part.open("wb") as f:
                async for chunk in r.aiter_bytes(CHUNK):
                    f.write(chunk)
                    h.update(chunk)
                    job.done += len(chunk)
        if job.sha256 and h.hexdigest().lower() != job.sha256.lower():
            part.rename(part.with_suffix(".bad"))
            raise NasError("체크섬(sha256)이 맞지 않아요. 파일이 깨졌을 수 있어요.")
        part.rename(job.target)
        job.state = "완료"
    except Exception as e:  # noqa: BLE001
        job.state, job.error = "실패", str(e) or type(e).__name__
        log.warning("다운로드 실패 %s: %s", job.url, job.error)
        if part.exists():
            part.unlink(missing_ok=True)
    finally:
        job.finished = time.time()
        if own:
            await client.aclose()


async def start(url: str, folder: str, filename: str = "", sha256: str = "", client: httpx.AsyncClient | None = None) -> Job:
    global _next_id
    url = url.strip()
    await asyncio.to_thread(_check_public, url)
    target = _target(folder, _filename(url, filename))
    job = Job(id=_next_id, url=url, target=target, sha256=sha256.strip())
    _next_id += 1
    _jobs[job.id] = job
    job.task = asyncio.create_task(_run(job, client))
    return job


def jobs() -> list[Job]:
    return sorted(_jobs.values(), key=lambda j: j.id, reverse=True)


def _rel(p: Path) -> str:
    try:
        return "/" + str(p.relative_to(nasfiles.root()))
    except (ValueError, NasError):
        return str(p)


def fmt(job: Job) -> str:
    size = nasfiles._human(job.total) if job.total else "?"
    if job.state == "받는 중" and job.total:
        prog = f" {job.done / job.total * 100:.0f}% ({nasfiles._human(job.done)}/{size})"
    elif job.state == "받는 중":
        prog = f" {nasfiles._human(job.done)}"
    else:
        prog = f" {size}" if job.state == "완료" else ""
    err = f" — {job.error}" if job.error else ""
    chk = " · sha256 확인함" if job.sha256 and job.state == "완료" else ""
    return f"#{job.id} [{job.state}]{prog} {_rel(job.target)}{chk}{err}"
