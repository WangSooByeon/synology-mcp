"""인터넷 파일(ISO, 설치 프로그램 등)을 NAS 폴더로 바로 내려받기.

- 쓰기 가능하게 연결한 폴더(docker-compose 의 volumes, :ro 없이) 안에만 저장한다.
- 받는 동안은 "이름.part" 로 쓰고, 다 받으면 이름을 바꾼다. 같은 이름이 있으면 덮어쓰지 않는다.
- 집 안 네트워크 주소(사설 IP, localhost)로는 요청하지 않는다 (app/urlguard.py,
  리다이렉트 단계마다 재검사). DNS 리바인딩 한계는 urlguard 모듈 설명 참고.
- 크기 상한(DOWNLOAD_MAX_BYTES, 기본 20GB)·디스크 여유·동시 작업 수(기본 3개)를
  넘으면 거부하거나 받는 도중 중단한다. 취소는 cancel(job_id).
- sha256 을 주면 다 받은 뒤 확인하고, 다르면 ".bad" 로 남긴다.
- 끝난 작업 기록은 7일/최대 100개까지만 남기고 정리한다(파일 자체는 지우지 않음).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from . import nasfiles, urlguard
from .nasfiles import NasError

log = logging.getLogger(__name__)

_BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
CHUNK = 1024 * 1024
DEFAULT_MAX_BYTES = 20 * 1024**3  # DOWNLOAD_MAX_BYTES 환경변수로 바꿀 수 있다
MAX_CONCURRENT = 3  # 동시에 받을 수 있는 작업 수 (초과하면 거부)
MAX_JOBS_KEPT = 100  # 끝난 작업 기록을 남기는 최대 개수
JOB_RETENTION_S = 7 * 24 * 3600  # 끝난 작업 기록 보관 기간
DISK_RESERVE_BYTES = 100 * 1024 * 1024  # 디스크에 이만큼은 남겨 두고 받는다
_ACTIVE_STATES = ("대기", "받는 중")


@dataclass
class Job:
    id: int
    url: str
    target: Path
    sha256: str = ""
    state: str = "대기"  # 대기 / 받는 중 / 완료 / 실패 / 취소
    done: int = 0
    total: int = 0
    error: str = ""
    started: float = field(default_factory=time.time)
    finished: float = 0.0
    task: asyncio.Task | None = None


_jobs: dict[int, Job] = {}
_next_id = 1


def _max_bytes() -> int:
    try:
        v = int(os.environ.get("DOWNLOAD_MAX_BYTES") or 0)
    except ValueError:
        v = 0
    return v if v > 0 else DEFAULT_MAX_BYTES


def _free_bytes(path: Path) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def _check_public(url: str) -> None:
    try:
        urlguard.check_url(url, require_resolvable=True)
    except urlguard.BlockedUrlError as e:
        msg = str(e)
        if "집 안 네트워크" in msg:
            msg = "집 안 네트워크 주소로는 받을 수 없어요."
        elif "주소만 열 수" in msg:
            msg = "http(s):// 로 시작하는 주소만 받을 수 있어요."
        raise NasError(msg) from e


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
        client = httpx.AsyncClient(follow_redirects=False, timeout=httpx.Timeout(60, connect=20))
    max_bytes = _max_bytes()
    try:
        job.state = "받는 중"
        # 리다이렉트 단계마다 _check_public 재검사 (주입된 client라도 마찬가지)
        async with urlguard.guarded_stream(
            client, job.url, max_redirects=10, check=lambda u: _check_public(u)
        ) as r:
            r.raise_for_status()
            declared = r.headers.get("content-length") or ""
            job.total = int(declared) if declared.isdigit() else 0
            if job.total > max_bytes:
                raise NasError(
                    f"파일이 너무 커요 ({nasfiles._human(job.total)}). "
                    f"상한은 {nasfiles._human(max_bytes)}예요 (DOWNLOAD_MAX_BYTES)."
                )
            free = _free_bytes(part.parent)
            if job.total and job.total > free - DISK_RESERVE_BYTES:
                raise NasError(
                    f"디스크 여유가 부족해요 (필요 {nasfiles._human(job.total)}, "
                    f"여유 {nasfiles._human(free)})."
                )
            with part.open("wb") as f:
                async for chunk in r.aiter_bytes(CHUNK):
                    if job.done + len(chunk) > max_bytes:
                        raise NasError(
                            f"파일이 너무 커서 중단했어요 (상한 {nasfiles._human(max_bytes)}, "
                            "DOWNLOAD_MAX_BYTES)."
                        )
                    if _free_bytes(part.parent) - len(chunk) < DISK_RESERVE_BYTES:
                        raise NasError("디스크 여유가 부족해져서 중단했어요.")
                    f.write(chunk)
                    h.update(chunk)
                    job.done += len(chunk)
        if job.sha256 and h.hexdigest().lower() != job.sha256.lower():
            part.rename(part.with_suffix(".bad"))
            raise NasError("체크섬(sha256)이 맞지 않아요. 파일이 깨졌을 수 있어요.")
        part.rename(job.target)
        job.state = "완료"
        if not job.total:
            job.total = job.done
    except asyncio.CancelledError:
        job.state, job.error = "취소", ""
        part.unlink(missing_ok=True)
        log.info("다운로드 취소 %s", job.url)
        raise
    except Exception as e:  # noqa: BLE001
        job.state, job.error = "실패", str(e) or type(e).__name__
        log.warning("다운로드 실패 %s: %s", job.url, job.error)
        if part.exists():
            part.unlink(missing_ok=True)
    finally:
        job.finished = time.time()
        if own:
            await client.aclose()


def _cleanup_jobs(now: float | None = None) -> int:
    """오래된(7일) 끝난 작업 기록을 지우고, 전체 기록이 100개를 넘으면 오래된 끝난 것부터 지운다.

    받는 중인 작업은 지우지 않는다. 파일 자체는 건드리지 않는다.
    """
    now = time.time() if now is None else now
    removed = 0
    for job in list(_jobs.values()):
        if job.state not in _ACTIVE_STATES and job.finished and now - job.finished > JOB_RETENTION_S:
            del _jobs[job.id]
            removed += 1
    if len(_jobs) > MAX_JOBS_KEPT:
        finished = sorted(
            (j for j in _jobs.values() if j.state not in _ACTIVE_STATES),
            key=lambda j: (j.finished or j.started, j.id),
        )
        for job in finished:
            if len(_jobs) <= MAX_JOBS_KEPT:
                break
            del _jobs[job.id]
            removed += 1
    return removed


def _active_count() -> int:
    return sum(1 for j in _jobs.values() if j.state in _ACTIVE_STATES)


async def start(url: str, folder: str, filename: str = "", sha256: str = "", client: httpx.AsyncClient | None = None) -> Job:
    global _next_id
    url = url.strip()
    _cleanup_jobs()
    if _active_count() >= MAX_CONCURRENT:
        raise NasError(f"지금 받는 파일이 {MAX_CONCURRENT}개예요. 하나 끝나면 다시 해 주세요.")
    await asyncio.to_thread(_check_public, url)
    target = _target(folder, _filename(url, filename))
    if _free_bytes(target.parent) <= DISK_RESERVE_BYTES:
        raise NasError("디스크 여유가 부족해요. 공간을 비우고 다시 해 주세요.")
    # 여기부터 await 없이 등록까지 — 동시 start()끼리 제한을 비껴가지 않게
    if _active_count() >= MAX_CONCURRENT:
        raise NasError(f"지금 받는 파일이 {MAX_CONCURRENT}개예요. 하나 끝나면 다시 해 주세요.")
    job = Job(id=_next_id, url=url, target=target, sha256=sha256.strip())
    _next_id += 1
    _jobs[job.id] = job
    job.task = asyncio.create_task(_run(job, client))
    return job


async def cancel(job_id: int) -> bool:
    """받는 중인 작업을 취소한다. 취소했으면 True, 없거나 이미 끝났으면 False.

    받던 ".part" 파일은 지운다.
    """
    job = _jobs.get(job_id)
    if job is None or job.state not in _ACTIVE_STATES or job.task is None or job.task.done():
        return False
    job.task.cancel()
    try:
        await job.task
    except asyncio.CancelledError:
        pass
    if job.state in _ACTIVE_STATES:  # 시작 전에 취소돼 _run이 정리 못 한 경우
        job.state, job.error = "취소", ""
        job.finished = time.time()
        job.target.with_name(job.target.name + ".part").unlink(missing_ok=True)
    return True


def jobs() -> list[Job]:
    _cleanup_jobs()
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
    elif job.state == "취소" and job.done:
        prog = f" {nasfiles._human(job.done)}까지 받음"
    else:
        prog = f" {size}" if job.state == "완료" else ""
    err = f" — {job.error}" if job.error else ""
    chk = " · sha256 확인함" if job.sha256 and job.state == "완료" else ""
    return f"#{job.id} [{job.state}]{prog} {_rel(job.target)}{chk}{err}"
