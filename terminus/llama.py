import collections
import hashlib
import json
import logging
import re
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import Config
from .model import MODEL_ALIAS, Answer, ModelError, ask, prompt_sha256

log = logging.getLogger('terminus.llama')

WARMUP_NAME = 'warmup'
READY_TIMEOUT = 1800
WARMUP_TIMEOUT = 1800
REQUEST_TIMEOUT = 600


class LlamaError(ModelError):
    pass


def free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def http_json(url: str, payload: dict | None = None, timeout: float = 30) -> dict:
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    request = urllib.request.Request(url, data=data, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        with e:
            raise LlamaError(f'HTTP {e.code} from {url}: {e.read()[:300].decode(errors="replace")}') from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise LlamaError(f'{type(e).__name__} from {url}: {e}') from e


class LlamaServer:
    def __init__(self, command: list[str], model_path: Path, slots: int, ctx_per_slot: int, threads: int | None,
                 extra_args: tuple[str, ...], cache_dir: Path, model_sha256: str = ''):
        self.command = command
        self.model_path = model_path
        self.model_sha256 = model_sha256
        self.slots = slots
        self.ctx_per_slot = ctx_per_slot
        self.threads = threads
        self.extra_args = extra_args
        self.cache_dir = cache_dir
        self.process: subprocess.Popen | None = None
        self.port = 0
        self.build_info = ''
        self.prepared_sha: str | None = None
        self.output_tail: collections.deque[str] = collections.deque(maxlen=40)

    @property
    def base_url(self) -> str:
        return f'http://127.0.0.1:{self.port}'

    def args(self) -> list[str]:
        args = [*self.command, '-m', str(self.model_path), '--alias', MODEL_ALIAS,
                '--host', '127.0.0.1', '--port', str(self.port),
                '--parallel', str(self.slots), '-c', str(self.slots * self.ctx_per_slot),
                '--jinja', '--no-webui', '--cache-ram', '0', '--slot-save-path', str(self.cache_dir),
                '--kv-unified']
        if self.threads:
            args += ['-t', str(self.threads)]
        return args + list(self.extra_args)

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def exits_within(self, seconds: float) -> bool:
        if self.process is None:
            return True
        try:
            self.process.wait(seconds)
            return True
        except subprocess.TimeoutExpired:
            return False

    def start(self) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.port = free_port()
        self.prepared_sha = None
        self.output_tail.clear()
        args = self.args()
        log.info('starting llama-server: %s', subprocess.list2cmdline(args))
        started = time.monotonic()
        self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace')
        threading.Thread(target=self._read_output, args=(self.process,), daemon=True).start()
        while True:
            if self.process.poll() is not None:
                raise LlamaError(f'llama-server exited with code {self.process.returncode}:\n'
                                 + '\n'.join(self.output_tail))
            try:
                http_json(self.base_url + '/health', timeout=5)
                break
            except LlamaError:
                pass
            if time.monotonic() - started > READY_TIMEOUT:
                self.stop()
                raise LlamaError(f'llama-server not ready after {READY_TIMEOUT} s')
            time.sleep(0.5)
        self.build_info = str(http_json(self.base_url + '/props').get('build_info', ''))
        log.info('llama-server ready in %.0f s (build %s)', time.monotonic() - started, self.build_info or 'unknown')

    def _read_output(self, process: subprocess.Popen) -> None:
        with process.stdout:
            for line in process.stdout:
                line = line.rstrip()
                self.output_tail.append(line)
                log.debug('llama-server: %s', line)

    def stop(self) -> None:
        if self.process is None or self.process.poll() is not None:
            return
        log.info('stopping llama-server')
        self.process.terminate()
        try:
            self.process.wait(15)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def model_identity(self) -> str:
        if self.model_sha256:
            return self.model_sha256
        st = self.model_path.stat()
        return f'{self.model_path.name}:{st.st_size}:{st.st_mtime_ns}'

    def cache_name(self, system: str) -> str:
        prompt = prompt_sha256(system)
        key = json.dumps([self.model_identity(), prompt, self.ctx_per_slot, self.build_info])
        stem = re.sub(r'[^A-Za-z0-9._-]', '_', self.model_path.stem)[:80]
        return f'{stem}.prompt-{prompt[:8]}.{hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]}.bin'

    def _slot_action(self, slot: int, action: str, name: str) -> dict:
        return http_json(f'{self.base_url}/slots/{slot}?action={action}', {'filename': name}, timeout=600)

    def prepare(self, system: str) -> None:
        name = self.cache_name(system)
        path = self.cache_dir / name
        started = time.monotonic()
        restored = False
        if path.is_file():
            try:
                for slot in range(self.slots):
                    self._slot_action(slot, 'restore', name)
                restored = True
                log.info('slot cache restored into %d slot(s) in %.1f s', self.slots, time.monotonic() - started)
            except LlamaError as e:
                log.warning('slot cache restore failed, rebuilding it: %s', e)
                path.unlink(missing_ok=True)
        if not restored:
            log.info('filling the prompt cache (takes a few minutes on CPU)')
            try:
                ask(self.base_url, system, WARMUP_NAME, timeout=WARMUP_TIMEOUT, slot=0)
            except ModelError as e:
                raise LlamaError(f'warm-up request failed: {e}') from e
            saved_from = None
            for slot in range(self.slots):
                if self._slot_action(slot, 'save', name).get('n_saved', 1):
                    saved_from = slot
                    break
            if saved_from is None:
                raise LlamaError('the warm-up request left no cached tokens in any slot')
            for slot in range(self.slots):
                if slot != saved_from:
                    self._slot_action(slot, 'restore', name)
            log.info('prompt cache filled and saved in %.0f s', time.monotonic() - started)
        for old in self.cache_dir.glob('*.bin'):
            if old.name != name:
                log.info('deleting old slot cache %s', old.name)
                old.unlink(missing_ok=True)
        self.prepared_sha = prompt_sha256(system)


class Evaluator:
    def __init__(self, cfg: Config, server: LlamaServer | None):
        self.cfg = cfg
        self.server = server
        self.lock = threading.Lock()
        self.model_name = server.model_path.name if server else 'external'

    def _make_ready(self, system: str) -> None:
        with self.lock:
            if not self.server.alive():
                if self.server.process is not None:
                    log.warning('llama-server is not running (exit code %s); restarting',
                                self.server.process.returncode)
                self.server.start()
            sha = prompt_sha256(system)
            if self.server.prepared_sha != sha:
                if self.server.prepared_sha is not None:
                    log.info('system prompt changed; preparing a new slot cache')
                self.server.prepare(system)

    def warm_up(self) -> None:
        if self.server:
            self._make_ready(self.cfg.system_prompt.get())

    def evaluate(self, username: str) -> tuple[Answer, str]:
        system = self.cfg.system_prompt.get()
        sha = prompt_sha256(system)
        if self.server is None:
            return ask(self.cfg.llama_server_url, system, username, timeout=REQUEST_TIMEOUT), sha
        self._make_ready(system)
        try:
            return ask(self.server.base_url, system, username, timeout=REQUEST_TIMEOUT), sha
        except ModelError:
            if not self.server.exits_within(2):
                raise
            log.warning('llama-server stopped during a request; restarting and retrying %s', username)
            self._make_ready(system)
            return ask(self.server.base_url, system, username, timeout=REQUEST_TIMEOUT), sha

    def close(self) -> None:
        if self.server:
            self.server.stop()
