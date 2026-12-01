import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .config import Config

log = logging.getLogger('terminus.lichess')

USER_AGENT = 'terminus-bot'
MISSING = 'missing'
OPEN = 'open'
CLOSED = 'closed'
MAX_RATE_LIMIT_RETRIES = 3
REQUIRED_SCOPES = ('web:mod', 'note:write')


class LichessError(Exception):
    pass


@dataclass(frozen=True)
class Account:
    status: str
    username: str


class LichessClient:
    def __init__(self, cfg: Config, sleep=time.sleep):
        self.base = cfg.lichess_url
        self.token = cfg.lichess_token
        self.sleep = sleep

    @property
    def can_close(self) -> bool:
        return self.token is not None

    def _request(self, method: str, path: str, authenticated: bool, form: dict | None = None,
                 body: bytes | None = None) -> tuple[int, dict]:
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
            if authenticated:
                headers['Authorization'] = 'Bearer ' + self.token.get()
            data = None
            if form is not None:
                data = urllib.parse.urlencode(form).encode('utf-8')
                headers['Content-Type'] = 'application/x-www-form-urlencoded'
            elif body is not None:
                data = body
                headers['Content-Type'] = 'text/plain'
            elif method == 'POST':
                data = b''
            request = urllib.request.Request(self.base + path, method=method, headers=headers, data=data)
            try:
                with urllib.request.urlopen(request, timeout=60) as r:
                    raw = r.read()
                    return r.status, json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as e:
                with e:
                    raw = e.read()
                if e.code == 429 and attempt < MAX_RATE_LIMIT_RETRIES:
                    log.warning('Lichess rate limit, waiting 60 s')
                    self.sleep(60)
                    continue
                if e.code == 404:
                    return 404, {}
                raise LichessError(f'{method} {path}: HTTP {e.code} {raw[:200].decode(errors="replace")}') from None
            except (urllib.error.URLError, OSError, ValueError) as e:
                raise LichessError(f'{method} {path}: {type(e).__name__}: {e}') from e
        raise LichessError(f'{method} {path}: still rate limited')

    def account(self, user_id: str) -> Account:
        status, data = self._request('GET', f'/api/user/{urllib.parse.quote(user_id)}', self.can_close)
        if status == 404:
            return Account(MISSING, user_id)
        username = data.get('username', user_id)
        return Account(CLOSED if data.get('disabled') else OPEN, username)

    def close(self, user_id: str) -> None:
        if not self.can_close:
            raise LichessError('no LICHESS_TOKEN configured')
        status, _ = self._request('POST', f'/mod/{urllib.parse.quote(user_id)}/close', True)
        if status == 404:
            raise LichessError(f'close {user_id}: HTTP 404')

    def add_mod_note(self, user_id: str, text: str) -> None:
        status, _ = self._request('POST', f'/api/user/{urllib.parse.quote(user_id)}/note', True,
                                  form={'text': text, 'mod': 'true', 'dox': 'false'})
        if status == 404:
            raise LichessError(f'note for {user_id}: HTTP 404')

    def token_scopes(self) -> list[str] | None:
        if not self.can_close:
            return None
        token = self.token.get()
        _, data = self._request('POST', '/api/token/test', False, body=token.encode('utf-8'))
        info = data.get(token)
        if not info:
            return None
        scopes = info.get('scopes') or []
        return [s.strip() for s in scopes.split(',')] if isinstance(scopes, str) else list(scopes)

    def missing_scopes(self) -> list[str] | None:
        scopes = self.token_scopes()
        return None if scopes is None else [s for s in REQUIRED_SCOPES if s not in scopes]
