import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

EXPLAIN = 'explain'
WATCHER = 'watcher'
USERNAMES = 'usernames'
SIGNUP = 'signup'
PRIORITY = {EXPLAIN: 0, WATCHER: 1, USERNAMES: 2, SIGNUP: 3}

PENDING = 'pending'
DONE = 'done'

BELOW_THRESHOLD = 'below_threshold'
MESSAGE_MOVED_OR_GONE = 'message_moved_or_gone'
CLOSED = 'closed'
ALREADY_CLOSED = 'already_closed'
DRY_RUN_BAN = 'dry_run_ban'
CLOSE_SUGGESTED = 'close_suggested'
MOVE_FAILED = 'move_failed'
REPLIED = 'replied'
MODEL_ERROR = 'model_error'
NO_ACCOUNT = 'no_account'
FAILED = 'failed'
QUEUE_FULL = 'queue_full'
SWITCHED_OFF = 'switched_off'
SEEN_BY_WATCHER = 'seen_by_watcher'

SCHEMA_VERSION = 2


def sightings_table(name: str) -> str:
    return f'''
CREATE TABLE {name} (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('{EXPLAIN}', '{WATCHER}', '{USERNAMES}', '{SIGNUP}')),
    priority INTEGER NOT NULL,
    seen_at TEXT NOT NULL,
    stream TEXT,
    topic TEXT,
    message_id INTEGER,
    rule TEXT,
    state TEXT NOT NULL DEFAULT '{PENDING}' CHECK (state IN ('{PENDING}', '{DONE}')),
    outcome TEXT,
    closed INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    finished_at TEXT,
    reply_message_id INTEGER,
    UNIQUE (source, message_id)
);'''


SIGHTINGS_COLUMNS = ('id, user_id, username, source, priority, seen_at, stream, topic, message_id, rule, state, '
                     'outcome, closed, attempts, finished_at, reply_message_id')

SIGHTINGS_INDEXES = '''
CREATE INDEX sightings_queue ON sightings (state, priority, id);
CREATE INDEX sightings_seen_at ON sightings (seen_at);
CREATE INDEX sightings_user ON sightings (user_id);
'''

EVALUATIONS_INDEXES = '''
CREATE INDEX evaluations_evaluated_at ON evaluations (evaluated_at);
'''

SCHEMA = f'''
CREATE TABLE evaluations (
    user_id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    score REAL NOT NULL,
    close INTEGER NOT NULL,
    found TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_sha256 TEXT NOT NULL,
    evaluated_at TEXT NOT NULL,
    seconds REAL NOT NULL
);
{EVALUATIONS_INDEXES}
{sightings_table('sightings')}
{SIGHTINGS_INDEXES}
CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
'''


@dataclass(frozen=True)
class Evaluation:
    user_id: str
    username: str
    score: float
    close: bool
    found: str
    model: str
    prompt_sha256: str
    evaluated_at: datetime
    seconds: float


@dataclass(frozen=True)
class Sighting:
    id: int
    user_id: str
    username: str
    source: str
    seen_at: datetime
    stream: str | None
    topic: str | None
    message_id: int | None
    rule: str | None
    state: str
    outcome: str | None
    closed: bool
    attempts: int


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_text(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def end_text(end: datetime | None) -> str:
    return '9999-12-31 23:59:59' if end is None else to_text(end)


def from_text(text: str) -> datetime:
    return datetime.strptime(text, '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)


class Database:
    def __init__(self, path: str | Path):
        if str(path) != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), timeout=30, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute('PRAGMA journal_mode = WAL')
        self.conn.execute('PRAGMA busy_timeout = 30000')
        self._migrate()

    def close(self) -> None:
        self.conn.close()

    def _migrate(self) -> None:
        version = self.conn.execute('PRAGMA user_version').fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(f'database schema version {version} is newer than this program ({SCHEMA_VERSION})')
        if version == 0:
            self.conn.executescript(f'BEGIN; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;')
            return
        self.conn.executescript(f'''BEGIN;
{sightings_table('sightings_new')}
INSERT INTO sightings_new ({SIGHTINGS_COLUMNS}) SELECT {SIGHTINGS_COLUMNS} FROM sightings;
DROP TABLE sightings;
ALTER TABLE sightings_new RENAME TO sightings;
{SIGHTINGS_INDEXES}
{EVALUATIONS_INDEXES}
PRAGMA user_version = {SCHEMA_VERSION};
COMMIT;''')

    def add_sighting(self, source: str, user_id: str, username: str, seen_at: datetime, stream: str, topic: str,
                     message_id: int, rule: str | None = None) -> int | None:
        cur = self.conn.execute(
            'INSERT OR IGNORE INTO sightings (user_id, username, source, priority, seen_at, stream, topic, '
            'message_id, rule) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (user_id, username, source, PRIORITY[source], to_text(seen_at), stream, topic, message_id, rule))
        return cur.lastrowid if cur.rowcount else None

    def add_signup(self, user_id: str, username: str, seen_at: datetime) -> int | None:
        cur = self.conn.execute(
            'INSERT INTO sightings (user_id, username, source, priority, seen_at) SELECT ?, ?, ?, ?, ? '
            'WHERE NOT EXISTS (SELECT 1 FROM sightings WHERE user_id = ? AND source = ?)',
            (user_id, username, SIGNUP, PRIORITY[SIGNUP], to_text(seen_at), user_id, SIGNUP))
        return cur.lastrowid if cur.rowcount else None

    def trim_signups(self, keep: int, now: datetime | None = None) -> int:
        cur = self.conn.execute(
            'UPDATE sightings SET state = ?, outcome = ?, finished_at = ? WHERE id IN ('
            'SELECT id FROM sightings WHERE state = ? AND source = ? ORDER BY id DESC LIMIT -1 OFFSET ?)',
            (DONE, QUEUE_FULL, to_text(now or utc_now()), PENDING, SIGNUP, keep))
        return cur.rowcount

    def seen_by_watcher(self, user_id: str) -> bool:
        return self.conn.execute('SELECT 1 FROM sightings WHERE user_id = ? AND source = ? LIMIT 1',
                                 (user_id, WATCHER)).fetchone() is not None

    def next_pending(self) -> Sighting | None:
        row = self.conn.execute(
            'SELECT * FROM sightings WHERE state = ? ORDER BY priority, id LIMIT 1', (PENDING,)).fetchone()
        return _sighting(row) if row else None

    def get_sighting(self, sighting_id: int) -> Sighting | None:
        row = self.conn.execute('SELECT * FROM sightings WHERE id = ?', (sighting_id,)).fetchone()
        return _sighting(row) if row else None

    def add_attempt(self, sighting_id: int) -> int:
        self.conn.execute('UPDATE sightings SET attempts = attempts + 1 WHERE id = ?', (sighting_id,))
        return self.conn.execute('SELECT attempts FROM sightings WHERE id = ?', (sighting_id,)).fetchone()[0]

    def finish(self, sighting_id: int, outcome: str, closed: bool = False, reply_message_id: int | None = None,
               now: datetime | None = None) -> None:
        self.conn.execute(
            'UPDATE sightings SET state = ?, outcome = ?, closed = ?, reply_message_id = ?, finished_at = ? '
            'WHERE id = ?',
            (DONE, outcome, int(closed), reply_message_id, to_text(now or utc_now()), sighting_id))

    def get_evaluation(self, user_id: str) -> Evaluation | None:
        row = self.conn.execute('SELECT * FROM evaluations WHERE user_id = ?', (user_id,)).fetchone()
        if not row:
            return None
        return Evaluation(
            user_id=row['user_id'], username=row['username'], score=row['score'], close=bool(row['close']),
            found=row['found'], model=row['model'], prompt_sha256=row['prompt_sha256'],
            evaluated_at=from_text(row['evaluated_at']), seconds=row['seconds'])

    def save_evaluation(self, ev: Evaluation) -> None:
        self.conn.execute(
            'INSERT OR REPLACE INTO evaluations (user_id, username, score, close, found, model, prompt_sha256, '
            'evaluated_at, seconds) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (ev.user_id, ev.username, ev.score, int(ev.close), ev.found, ev.model, ev.prompt_sha256,
             to_text(ev.evaluated_at), ev.seconds))

    def counts(self, start: datetime, end: datetime | None = None, signups: bool = False) -> tuple[int, int]:
        row = self.conn.execute(
            'SELECT COUNT(DISTINCT s.user_id), COUNT(DISTINCT e.user_id) FROM sightings s '
            'LEFT JOIN evaluations e ON e.user_id = s.user_id '
            f'WHERE s.seen_at >= ? AND s.seen_at < ? AND s.source {"=" if signups else "!="} ?',
            (to_text(start), end_text(end), SIGNUP)).fetchone()
        return row[0], row[1]

    def average_seconds(self, start: datetime, end: datetime | None = None) -> float | None:
        row = self.conn.execute(
            'SELECT AVG(seconds) FROM evaluations WHERE evaluated_at >= ? AND evaluated_at < ?',
            (to_text(start), end_text(end))).fetchone()
        return row[0]

    def get_setting(self, key: str) -> str | None:
        row = self.conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))


def _sighting(row: sqlite3.Row) -> Sighting:
    return Sighting(
        id=row['id'], user_id=row['user_id'], username=row['username'], source=row['source'],
        seen_at=from_text(row['seen_at']), stream=row['stream'], topic=row['topic'],
        message_id=row['message_id'], rule=row['rule'], state=row['state'], outcome=row['outcome'],
        closed=bool(row['closed']), attempts=row['attempts'])
