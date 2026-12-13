import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request

from .config import Config
from .db import SIGNUP, Database, utc_now
from .lichess import USER_AGENT
from .parsing import USERNAME, user_id

log = logging.getLogger('terminus.modstream')

STREAM_PATH = '/api/stream/mod'
READ_TIMEOUT = 600
OFF_POLL = 30
RECONNECT_WAIT = 10
MAX_RECONNECT_WAIT = 300
RATE_LIMIT_WAIT = 120
REFUSED_WAIT = 900
TRANSIENT_GRACE = 900
REPORT_INTERVAL = 24 * 3600
QUEUE_FULL_REPORT_INTERVAL = 3600
VALID_USERNAME = re.compile(USERNAME)
EXTRA = {'source': SIGNUP}


class Problems:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.failing_since: float | None = None
        self.failures = 0
        self.last_report: float | None = None

    def failed(self, problem: str, serious: bool) -> None:
        now = self.clock()
        if self.failing_since is None:
            self.failing_since = now
        self.failures += 1
        due = serious or now - self.failing_since >= TRANSIENT_GRACE
        if due and (self.last_report is None or now - self.last_report >= REPORT_INTERVAL):
            log.error("suspicious signups: can't read the Lichess mod stream (%d failed attempt(s) so far): %s",
                      self.failures, problem, extra={**EXTRA, 'failures': self.failures})
            self.last_report = now
        else:
            log.debug('suspicious signups: mod stream attempt failed: %s', problem, extra=EXTRA)

    def connected(self) -> None:
        if self.last_report is not None:
            log.info('suspicious signups: reading the Lichess mod stream again after %d failed attempt(s)',
                     self.failures, extra={**EXTRA, 'failures': self.failures})
        self.failing_since = None
        self.failures = 0
        self.last_report = None


class ModStream:
    def __init__(self, cfg: Config, db: Database, wake: threading.Event, opener=urllib.request.urlopen,
                 sleep=None, clock=time.monotonic):
        self.cfg = cfg
        self.db = db
        self.wake = wake
        self.opener = opener
        self.sleep = sleep
        self.clock = clock
        self.problems = Problems(clock)
        self.transient_failures = 0
        self.dropped = 0
        self.last_drop_report: float | None = None

    def enabled(self) -> bool:
        return self.cfg.susp_signups is not None and self.cfg.susp_signups.get()

    def run(self, stop: threading.Event) -> None:
        sleep = self.sleep or stop.wait
        while not stop.is_set():
            if not self.enabled():
                sleep(OFF_POLL)
                continue
            wait = self.read(stop)
            if wait:
                sleep(wait)

    def read(self, stop: threading.Event) -> float:
        request = urllib.request.Request(self.cfg.lichess_url + STREAM_PATH, headers={
            'Authorization': 'Bearer ' + self.cfg.lichess_token.get(), 'User-Agent': USER_AGENT})
        try:
            with self.opener(request, timeout=READ_TIMEOUT) as response:
                self.problems.connected()
                self.transient_failures = 0
                log.info('suspicious signups: reading the Lichess mod stream', extra=EXTRA)
                for raw in response:
                    if stop.is_set() or not self.enabled():
                        log.info('suspicious signups: stopped reading the Lichess mod stream', extra=EXTRA)
                        return 0
                    self.handle(raw)
            log.info('suspicious signups: the Lichess mod stream was closed by the server', extra=EXTRA)
            return RECONNECT_WAIT
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (401, 403):
                self.problems.failed(f'Lichess refused the token (HTTP {e.code}): reading the mod stream needs the '
                                     'web:mod scope and an account with the Admin permission', serious=True)
                return REFUSED_WAIT
            self.problems.failed(f'HTTP {e.code}', serious=False)
            return RATE_LIMIT_WAIT if e.code == 429 else self.backoff()
        except (OSError, http.client.HTTPException, ValueError) as e:
            self.problems.failed(f'{type(e).__name__}: {e}', serious=False)
            return self.backoff()

    def backoff(self) -> float:
        self.transient_failures += 1
        return min(MAX_RECONNECT_WAIT, RECONNECT_WAIT * 2 ** (self.transient_failures - 1))

    def handle(self, raw: bytes) -> None:
        line = raw.decode('utf-8', errors='replace').strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except ValueError:
            log.debug('suspicious signups: ignoring a line that is not JSON: %r', line[:200], extra=EXTRA)
            return
        if not isinstance(event, dict) or event.get('t') != 'signup' or event.get('suspIp') is not True:
            return
        username = event.get('username')
        if not isinstance(username, str) or not VALID_USERNAME.fullmatch(username):
            log.debug('suspicious signups: ignoring a signup without a valid username: %r', username,
                      extra=EXTRA)
            return
        uid = user_id(username)
        sighting_id = self.db.add_signup(uid, username, utc_now())
        if not sighting_id:
            return
        log.debug('queued signup %s', username, extra={**EXTRA, 'username': username, 'user_id': uid,
                                                       'sighting_id': sighting_id})
        dropped = self.db.trim_signups(self.cfg.susp_signups_max_queue)
        if dropped:
            self.report_dropped(dropped)
        self.wake.set()

    def report_dropped(self, dropped: int) -> None:
        self.dropped += dropped
        now = self.clock()
        if self.last_drop_report is None or now - self.last_drop_report >= QUEUE_FULL_REPORT_INTERVAL:
            log.warning('suspicious signups: queue full (%d), skipped %d of the oldest queued signup(s)',
                        self.cfg.susp_signups_max_queue, self.dropped,
                        extra={**EXTRA, 'skipped': self.dropped, 'max_queue': self.cfg.susp_signups_max_queue})
            self.dropped = 0
            self.last_drop_report = now
