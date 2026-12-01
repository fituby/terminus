import base64
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from .config import Config

log = logging.getLogger('terminus.zulip')

USER_AGENT = 'terminus-bot'
EVENTS_TIMEOUT = 150
MAX_RATE_LIMIT_RETRIES = 5


class ZulipError(Exception):
    def __init__(self, message: str, code: str = '', status: int = 0, detail: str = ''):
        super().__init__(message)
        self.code = code
        self.status = status
        self.detail = detail or message


@dataclass(frozen=True)
class Message:
    id: int
    stream: str
    topic: str
    sender_id: int
    sender_email: str
    content: str
    timestamp: int

    @classmethod
    def from_api(cls, data: dict) -> 'Message | None':
        if data.get('type') != 'stream':
            return None
        return cls(id=data['id'], stream=data['display_recipient'], topic=data['subject'],
                   sender_id=data['sender_id'], sender_email=data['sender_email'], content=data['content'],
                   timestamp=data['timestamp'])


@dataclass(frozen=True)
class Me:
    user_id: int
    full_name: str
    email: str


@dataclass(frozen=True)
class EventQueue:
    queue_id: str
    last_event_id: int
    max_message_id: int


class ZulipClient:
    def __init__(self, cfg: Config, sleep=time.sleep):
        self.base = cfg.zulip_url + '/api/v1'
        self.email = cfg.zulip_bot_email
        self.api_key = cfg.zulip_api_key
        self.sleep = sleep

    def _request(self, method: str, path: str, params: dict | None = None, timeout: float = 60) -> dict:
        encoded = {k: json.dumps(v) if isinstance(v, (list, dict, bool)) else str(v) for k, v in (params or {}).items()}
        query = urllib.parse.urlencode(encoded)
        url = self.base + path
        data = None
        if method == 'GET':
            url += ('?' + query) if query else ''
        else:
            data = query.encode('utf-8')
        for attempt in range(MAX_RATE_LIMIT_RETRIES + 1):
            auth = base64.b64encode(f'{self.email}:{self.api_key.get()}'.encode('utf-8')).decode('ascii')
            request = urllib.request.Request(url, data=data, method=method, headers={
                'Authorization': 'Basic ' + auth, 'User-Agent': USER_AGENT,
                'Content-Type': 'application/x-www-form-urlencoded'})
            try:
                with urllib.request.urlopen(request, timeout=timeout) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                with e:
                    try:
                        body = json.loads(e.read() or b'{}')
                    except ValueError:
                        body = {}
                if e.code == 429 and attempt < MAX_RATE_LIMIT_RETRIES:
                    wait = float(body.get('retry-after') or e.headers.get('Retry-After') or 10)
                    log.warning('Zulip rate limit, waiting %.0f s', wait)
                    self.sleep(wait)
                    continue
                raise ZulipError(f'{method} {path}: HTTP {e.code} {body.get("msg", "")}'.strip(),
                                 code=body.get('code', ''), status=e.code, detail=body.get('msg', '')) from None
            except (urllib.error.URLError, OSError, ValueError) as e:
                raise ZulipError(f'{method} {path}: {type(e).__name__}: {e}') from e
        raise ZulipError(f'{method} {path}: still rate limited')

    def me(self) -> Me:
        data = self._request('GET', '/users/me')
        return Me(user_id=data['user_id'], full_name=data['full_name'], email=data['email'])

    def register(self) -> EventQueue:
        data = self._request('POST', '/register', {'event_types': ['message'], 'apply_markdown': False})
        return EventQueue(queue_id=data['queue_id'], last_event_id=data['last_event_id'],
                          max_message_id=data['max_message_id'])

    def events(self, queue_id: str, last_event_id: int) -> list[dict]:
        data = self._request('GET', '/events', {'queue_id': queue_id, 'last_event_id': last_event_id},
                             timeout=EVENTS_TIMEOUT)
        return data.get('events', [])

    def messages_after(self, anchor: int, count: int = 1000) -> list[Message]:
        data = self._request('GET', '/messages', {'anchor': anchor, 'include_anchor': False, 'num_before': 0,
                                                  'num_after': count, 'apply_markdown': False})
        return [m for m in (Message.from_api(d) for d in data.get('messages', [])) if m]

    def message(self, message_id: int) -> Message | None:
        try:
            data = self._request('GET', f'/messages/{message_id}', {'apply_markdown': False})
        except ZulipError as e:
            if e.status in (400, 404):
                return None
            raise
        return Message.from_api(data['message'])

    def send(self, stream: str, topic: str, content: str) -> int:
        data = self._request('POST', '/messages', {'type': 'stream', 'to': stream, 'topic': topic,
                                                   'content': content})
        return data['id']

    def add_reaction(self, message_id: int, emoji_name: str) -> None:
        try:
            self._request('POST', f'/messages/{message_id}/reactions', {'emoji_name': emoji_name})
        except ZulipError as e:
            if 'already exists' not in str(e).lower():
                raise

    def remove_reaction(self, message_id: int, emoji_name: str) -> None:
        try:
            self._request('DELETE', f'/messages/{message_id}/reactions', {'emoji_name': emoji_name})
        except ZulipError as e:
            if e.status not in (400, 404):
                raise
            log.debug('reaction %s on message %d not removed: %s', emoji_name, message_id, e)

    def move(self, message_id: int, topic: str) -> None:
        self._request('PATCH', f'/messages/{message_id}', {
            'topic': topic, 'propagate_mode': 'change_one',
            'send_notification_to_old_thread': False, 'send_notification_to_new_thread': False})
