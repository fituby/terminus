import logging
import os
import shlex
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse

log = logging.getLogger('terminus.config')


class ConfigError(Exception):
    pass


class Secret:
    def __init__(self, name: str, value: str | None = None, path: Path | None = None):
        self.name = name
        self.path = path
        self._value = value
        self._stamp: tuple[int, int] | None = None
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f'Secret({self.name}, file={str(self.path)!r})' if self.path else f'Secret({self.name})'

    def get(self) -> str:
        if self.path is None:
            return self._value
        with self._lock:
            try:
                st = self.path.stat()
                stamp = (st.st_mtime_ns, st.st_size)
                if stamp != self._stamp:
                    text = self.path.read_text(encoding='utf-8-sig').strip()
                    if not text:
                        raise ConfigError(f'{self.name}_FILE {str(self.path)!r} is empty')
                    self._value, self._stamp = text, stamp
            except (OSError, ConfigError):
                if self._value is None:
                    raise
            return self._value


class LiveFlag:
    def __init__(self, name: str, value: bool = True, path: Path | None = None, fallback: bool = True):
        self.name = name
        self.path = path
        self.fallback = fallback
        self._value = value if path is None else fallback
        self._stamp: tuple[int, int] | None = None
        self._problem: str | None = None
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f'LiveFlag({self.name}, file={str(self.path)!r})' if self.path else f'LiveFlag({self.name}={self._value})'

    def get(self) -> bool:
        if self.path is None:
            return self._value
        with self._lock:
            problem = None
            try:
                st = self.path.stat()
                stamp = (st.st_mtime_ns, st.st_size)
                if stamp == self._stamp:
                    return self._value
                text = self.path.read_text(encoding='utf-8-sig').strip().lower()
                value = text in TRUE_WORDS if text in TRUE_WORDS | FALSE_WORDS else self.fallback
                if text not in TRUE_WORDS | FALSE_WORDS:
                    log.warning('%s_FILE contains %r, not 1 or 0: treating it as %d', self.name, text[:20],
                                self.fallback)
            except OSError as e:
                stamp, value, problem = None, self.fallback, str(e)
                if problem != self._problem:
                    log.warning('%s_FILE unreadable (%s): treating it as %d', self.name, e, self.fallback)
            if value != self._value:
                log.warning('%s is now %d (from %s)', self.name, value, self.path)
            self._value, self._stamp, self._problem = value, stamp, problem
            return self._value


@dataclass(frozen=True)
class Config:
    zulip_url: str
    zulip_bot_email: str
    zulip_api_key: Secret
    watcher_stream: str
    watcher_sender_email: str
    watcher_topic: str
    watcher_topic_prefix: str
    watcher_processed_topic: str
    closed_topic: str
    usernames_stream: str
    lichess_url: str
    lichess_token: Secret | None
    close_threshold: float
    suggest_close_threshold: float | None
    dry_run: LiveFlag
    susp_signups: LiveFlag | None
    susp_signups_topic: str
    susp_signups_max_queue: int
    system_prompt: Secret
    model_url: str
    model_sha256: str
    model_path: Path | None
    llama_server_url: str
    llama_server_bin: str
    llama_slots: int
    llama_ctx_per_slot: int
    llama_threads: int | None
    llama_extra_args: tuple[str, ...]
    data_dir: Path
    log_level: str
    log_format: str

    @property
    def db_path(self) -> Path:
        return self.data_dir / 'terminus.sqlite3'

    @property
    def models_dir(self) -> Path:
        return self.data_dir / 'models'

    @property
    def slot_cache_dir(self) -> Path:
        return self.data_dir / 'slot-cache'


REQUIRED = (
    'ZULIP_URL', 'ZULIP_BOT_EMAIL',
    'WATCHER_STREAM', 'WATCHER_SENDER_EMAIL', 'WATCHER_TOPIC', 'WATCHER_TOPIC_PREFIX',
    'WATCHER_PROCESSED_TOPIC', 'CLOSED_TOPIC', 'USERNAMES_STREAM',
)

SECRETS = ('ZULIP_API_KEY', 'LICHESS_TOKEN', 'SYSTEM_PROMPT')
OPTIONAL_SECRETS = ('LICHESS_TOKEN',)

DEFAULTS = {
    'LICHESS_URL': 'https://lichess.org',
    'CLOSE_THRESHOLD': '0.98',
    'DRY_RUN': '1',
    'SUSP_SIGNUPS': '0',
    'SUSP_SIGNUPS_MAX_QUEUE': '200',
    'LLAMA_SERVER_BIN': 'llama-server',
    'LLAMA_SLOTS': '1',
    'LLAMA_CTX_PER_SLOT': '4096',
    'DATA_DIR': 'data',
    'LOG_LEVEL': 'INFO',
    'LOG_FORMAT': 'json',
}

TRUE_WORDS = {'1', 'true', 'yes', 'on'}
FALSE_WORDS = {'0', 'false', 'no', 'off'}


def read_env_file(path: str | Path) -> dict[str, str]:
    values = {}
    for line in Path(path).read_text(encoding='utf-8-sig').splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#') or '=' not in stripped:
            continue
        key, value = line.lstrip().split('=', 1)
        values[key.strip()] = value
    return values


def merged_environment(environ: Mapping[str, str], env_file: str | Path | None) -> dict[str, str]:
    values = read_env_file(env_file) if env_file else {}
    values.update(environ)
    return values


def load_config(env: Mapping[str, str]) -> Config:
    errors: list[str] = []

    def get(name: str) -> str:
        return env.get(name, DEFAULTS.get(name, '')).strip()

    for name in REQUIRED:
        if not get(name):
            errors.append(f'{name} is required')

    secrets = {}
    for name in SECRETS:
        value, path = env.get(name, '').strip(), get(name + '_FILE')
        if value and path:
            errors.append(f'set either {name} or {name}_FILE, not both')
        elif path:
            secret = Secret(name, path=Path(path))
            try:
                secret.get()
            except OSError as e:
                errors.append(f'{name}_FILE: {e}')
            except ConfigError as e:
                errors.append(str(e))
            secrets[name] = secret
        elif value:
            secrets[name] = Secret(name, value=value)
        elif name not in OPTIONAL_SECRETS:
            errors.append(f'{name} or {name}_FILE is required')

    def number(name: str, kind, low, high=None):
        raw = get(name)
        try:
            value = kind(raw)
        except ValueError:
            errors.append(f'{name} must be a {kind.__name__}, got {raw!r}')
            return None
        if value < low or (high is not None and value > high):
            limits = f'between {low} and {high}' if high is not None else f'at least {low}'
            errors.append(f'{name} must be {limits}, got {raw!r}')
            return None
        return value

    threshold = number('CLOSE_THRESHOLD', float, 0.0, 1.0)
    suggest_threshold = number('SUGGEST_CLOSE_THRESHOLD', float, 0.0, 1.0) if get('SUGGEST_CLOSE_THRESHOLD') else None
    slots = number('LLAMA_SLOTS', int, 1)
    ctx = number('LLAMA_CTX_PER_SLOT', int, 512)
    threads = number('LLAMA_THREADS', int, 1) if get('LLAMA_THREADS') else None

    dry_run_raw = get('DRY_RUN').lower()
    if dry_run_raw not in TRUE_WORDS | FALSE_WORDS:
        errors.append(f'DRY_RUN must be 1 or 0, got {get("DRY_RUN")!r}')
    if get('DRY_RUN_FILE'):
        if env.get('DRY_RUN', '').strip():
            errors.append('set either DRY_RUN or DRY_RUN_FILE, not both')
        dry_run = LiveFlag('DRY_RUN', path=Path(get('DRY_RUN_FILE')))
    else:
        dry_run = LiveFlag('DRY_RUN', value=dry_run_raw not in FALSE_WORDS)
        if not dry_run.get() and 'LICHESS_TOKEN' not in secrets:
            errors.append('LICHESS_TOKEN or LICHESS_TOKEN_FILE is required when DRY_RUN=0')

    susp_raw = get('SUSP_SIGNUPS').lower()
    if susp_raw not in TRUE_WORDS | FALSE_WORDS:
        errors.append(f'SUSP_SIGNUPS must be 1 or 0, got {get("SUSP_SIGNUPS")!r}')
    susp_signups = None
    if get('SUSP_SIGNUPS_FILE'):
        if env.get('SUSP_SIGNUPS', '').strip():
            errors.append('set either SUSP_SIGNUPS or SUSP_SIGNUPS_FILE, not both')
        susp_signups = LiveFlag('SUSP_SIGNUPS', path=Path(get('SUSP_SIGNUPS_FILE')), fallback=False)
    elif susp_raw in TRUE_WORDS:
        susp_signups = LiveFlag('SUSP_SIGNUPS', value=True)
    if susp_signups is not None:
        if not get('SUSP_SIGNUPS_TOPIC'):
            errors.append('SUSP_SIGNUPS_TOPIC is required with SUSP_SIGNUPS or SUSP_SIGNUPS_FILE')
        if 'LICHESS_TOKEN' not in secrets:
            errors.append('LICHESS_TOKEN or LICHESS_TOKEN_FILE is required with SUSP_SIGNUPS or SUSP_SIGNUPS_FILE')
    susp_max_queue = number('SUSP_SIGNUPS_MAX_QUEUE', int, 1)

    log_level = get('LOG_LEVEL').upper()
    if not isinstance(logging.getLevelName(log_level), int):
        errors.append(f'LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR, got {get("LOG_LEVEL")!r}')
    log_format = get('LOG_FORMAT').lower()
    if log_format not in ('json', 'text'):
        errors.append(f'LOG_FORMAT must be json or text, got {get("LOG_FORMAT")!r}')

    try:
        extra_args = tuple(shlex.split(get('LLAMA_EXTRA_ARGS')))
    except ValueError as e:
        errors.append(f'LLAMA_EXTRA_ARGS: {e}')
        extra_args = ()

    data_dir = Path(get('DATA_DIR'))
    server_url = get('LLAMA_SERVER_URL').rstrip('/')
    model_url = get('MODEL_URL')
    model_sha256 = get('MODEL_SHA256').lower()
    if model_sha256 and (len(model_sha256) != 64 or any(c not in '0123456789abcdef' for c in model_sha256)):
        errors.append('MODEL_SHA256 must be 64 hex characters')
    if model_url and not model_sha256:
        errors.append('MODEL_SHA256 is required when MODEL_URL is set')

    model_path = None
    if get('MODEL_PATH'):
        model_path = Path(get('MODEL_PATH'))
    elif model_url:
        file_name = os.path.basename(urlparse(model_url).path)
        if file_name.endswith('.gguf'):
            model_path = data_dir / 'models' / file_name
        else:
            errors.append('MODEL_URL must end with a .gguf file name, or set MODEL_PATH')
    if not server_url:
        if model_path is None and not model_url:
            errors.append('MODEL_URL or MODEL_PATH is required unless LLAMA_SERVER_URL is set')
        elif model_path is not None and not model_url and not model_path.is_file():
            errors.append(f'MODEL_PATH: no such file {str(model_path)!r} (and no MODEL_URL to download it)')

    if errors:
        raise ConfigError('Configuration errors:\n  ' + '\n  '.join(errors))

    return Config(
        zulip_url=get('ZULIP_URL').rstrip('/'),
        zulip_bot_email=get('ZULIP_BOT_EMAIL'),
        zulip_api_key=secrets['ZULIP_API_KEY'],
        watcher_stream=get('WATCHER_STREAM'),
        watcher_sender_email=get('WATCHER_SENDER_EMAIL'),
        watcher_topic=get('WATCHER_TOPIC'),
        watcher_topic_prefix=get('WATCHER_TOPIC_PREFIX'),
        watcher_processed_topic=get('WATCHER_PROCESSED_TOPIC'),
        closed_topic=get('CLOSED_TOPIC'),
        usernames_stream=get('USERNAMES_STREAM'),
        lichess_url=get('LICHESS_URL').rstrip('/'),
        lichess_token=secrets.get('LICHESS_TOKEN'),
        close_threshold=threshold,
        suggest_close_threshold=suggest_threshold,
        dry_run=dry_run,
        susp_signups=susp_signups,
        susp_signups_topic=get('SUSP_SIGNUPS_TOPIC'),
        susp_signups_max_queue=susp_max_queue,
        system_prompt=secrets['SYSTEM_PROMPT'],
        model_url=model_url,
        model_sha256=model_sha256,
        model_path=model_path,
        llama_server_url=server_url,
        llama_server_bin=get('LLAMA_SERVER_BIN'),
        llama_slots=slots,
        llama_ctx_per_slot=ctx,
        llama_threads=threads,
        llama_extra_args=extra_args,
        data_dir=data_dir,
        log_level=log_level,
        log_format=log_format,
    )
