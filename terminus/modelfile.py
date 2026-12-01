import hashlib
import http.client
import logging
import os
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config
from .db import Database

log = logging.getLogger('terminus.model')

CHUNK = 1 << 20
USER_AGENT = 'terminus-bot'
MAX_ATTEMPTS = 20
PROGRESS_SECONDS = 60


class ModelFileError(Exception):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(CHUNK), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _stamp(path: Path) -> str:
    st = path.stat()
    return f'{st.st_size}:{st.st_mtime_ns}'


def _setting_key(path: Path) -> str:
    return f'model_sha256:{path.resolve()}'


def verified_sha256(path: Path, db: Database) -> str:
    cached = db.get_setting(_setting_key(path))
    stamp = _stamp(path)
    if cached:
        cached_stamp, _, cached_sha = cached.rpartition(':')
        if cached_stamp == stamp:
            return cached_sha
    log.info('checking sha256 of %s', path)
    sha = sha256_file(path)
    db.set_setting(_setting_key(path), f'{stamp}:{sha}')
    return sha


def ensure_model(cfg: Config, db: Database, sleep=time.sleep) -> Path:
    path = cfg.model_path
    expected = cfg.model_sha256
    if path.is_file():
        if not expected or verified_sha256(path, db) == expected:
            log.info('model: %s', path)
            return path
        problem = "doesn't match MODEL_SHA256"
    else:
        problem = 'is missing'
    if not cfg.model_url:
        raise ModelFileError(f'{path} {problem} and MODEL_URL is empty')
    models_dir = cfg.models_dir.resolve()
    if path.resolve().parent != models_dir:
        raise ModelFileError(f'{path} {problem}; downloads only go to {cfg.models_dir} '
                             f'(leave MODEL_PATH unset, or fix MODEL_SHA256)')

    models_dir.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + '.part')
    for old in models_dir.iterdir():
        if old.is_file() and old.resolve() != part.resolve() and old.name.endswith(('.gguf', '.gguf.part')):
            log.info('deleting old model file %s', old)
            old.unlink()

    sha = download(cfg.model_url, part, expected, sleep)
    os.replace(part, path)
    db.set_setting(_setting_key(path), f'{_stamp(path)}:{sha}')
    log.info('model: %s', path)
    return path


def download(url: str, part: Path, expected_sha256: str, sleep=time.sleep) -> str:
    digest = hashlib.sha256()
    size = 0
    if part.is_file() and part.stat().st_size:
        log.info('resuming download, hashing the %d bytes already in %s', part.stat().st_size, part)
        with open(part, 'rb') as f:
            for chunk in iter(lambda: f.read(CHUNK), b''):
                digest.update(chunk)
                size += len(chunk)

    attempt = 0
    while True:
        if part.is_file() and part.stat().st_size != size:
            with open(part, 'r+b') as f:
                f.truncate(size)
        headers = {'User-Agent': USER_AGENT}
        if size:
            headers['Range'] = f'bytes={size}-'
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                if r.status != 206 and size:
                    log.info('server ignored the resume request, downloading from the start')
                    digest, size = hashlib.sha256(), 0
                remaining = int(r.headers.get('Content-Length') or 0)
                total = size + remaining
                free = shutil.disk_usage(part.parent).free
                if remaining > free:
                    raise ModelFileError(f'not enough disk space in {part.parent}: need {remaining} bytes, '
                                         f'{free} free')
                log.info('downloading %s (%.2f GB to go)', url, remaining / 1e9)
                last_report = time.monotonic()
                with open(part, 'ab' if size else 'wb') as f:
                    for chunk in iter(lambda: r.read(CHUNK), b''):
                        f.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                        if time.monotonic() - last_report >= PROGRESS_SECONDS:
                            last_report = time.monotonic()
                            log.info('downloaded %.2f of %.2f GB', size / 1e9, total / 1e9)
                if remaining and size < total:
                    raise http.client.IncompleteRead(b'', total - size)
            break
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 416 and size:
                break
            if e.code in (401, 403, 404, 410):
                raise ModelFileError(f'download failed: HTTP {e.code} for {url}') from e
            error = f'HTTP {e.code}'
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            error = f'{type(e).__name__}: {e}'
        attempt += 1
        if attempt >= MAX_ATTEMPTS:
            raise ModelFileError(f'download failed after {attempt} attempts: {error}')
        wait = min(60, 2 ** attempt)
        log.warning('download interrupted at %.2f GB (%s); retrying in %d s', size / 1e9, error, wait)
        sleep(wait)

    sha = digest.hexdigest()
    if expected_sha256 and sha != expected_sha256:
        part.unlink()
        raise ModelFileError(f'downloaded file has sha256 {sha}, expected {expected_sha256}')
    log.info('download complete, sha256 %s', sha)
    return sha
