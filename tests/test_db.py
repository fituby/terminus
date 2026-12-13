import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from terminus import db
from terminus.db import Database, Evaluation


V1_SIGHTINGS = '''
CREATE TABLE sightings (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    username TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('explain', 'watcher', 'usernames')),
    priority INTEGER NOT NULL,
    seen_at TEXT NOT NULL,
    stream TEXT NOT NULL,
    topic TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    rule TEXT,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'done')),
    outcome TEXT,
    closed INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    finished_at TEXT,
    reply_message_id INTEGER,
    UNIQUE (source, message_id)
);
CREATE INDEX sightings_queue ON sightings (state, priority, id);
CREATE INDEX sightings_seen_at ON sightings (seen_at);
CREATE TABLE evaluations (user_id TEXT PRIMARY KEY, username TEXT NOT NULL, score REAL NOT NULL,
    close INTEGER NOT NULL, found TEXT NOT NULL, model TEXT NOT NULL, prompt_sha256 TEXT NOT NULL,
    evaluated_at TEXT NOT NULL, seconds REAL NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
PRAGMA user_version = 1;
'''


def at(day, hour=12, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone.utc)


def evaluation(user_id, score=0.5, when=None):
    return Evaluation(user_id=user_id, username=user_id.title(), score=score, close=score >= 0.5, found='x',
                      model='model.gguf', prompt_sha256='abc', evaluated_at=when or at(29), seconds=27.5)


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.db = Database(':memory:')

    def tearDown(self):
        self.db.close()

    def add(self, source, user_id, message_id, seen_at=None, rule=None):
        return self.db.add_sighting(source, user_id, user_id.title(), seen_at or at(29), 'stream', 'topic',
                                    message_id, rule)

    def test_duplicate_message_is_ignored(self):
        self.assertIsNotNone(self.add(db.WATCHER, 'a', 100))
        self.assertIsNone(self.add(db.WATCHER, 'a', 100))
        self.assertIsNotNone(self.add(db.EXPLAIN, 'a', 100))

    def test_priority_then_oldest(self):
        self.add(db.USERNAMES, 'u1', 1)
        self.add(db.WATCHER, 'w1', 2)
        self.add(db.WATCHER, 'w2', 3)
        self.add(db.EXPLAIN, 'e1', 4)
        order = []
        while (s := self.db.next_pending()) is not None:
            order.append(s.user_id)
            self.db.finish(s.id, db.REPLIED)
        self.assertEqual(order, ['e1', 'w1', 'w2', 'u1'])

    def test_sighting_fields_and_finish(self):
        sid = self.add(db.WATCHER, 'baduser', 7, seen_at=at(29, 10, 5), rule='example-rule')
        s = self.db.next_pending()
        self.assertEqual((s.id, s.source, s.rule, s.message_id, s.state), (sid, db.WATCHER, 'example-rule', 7,
                                                                          db.PENDING))
        self.assertEqual(s.seen_at, at(29, 10, 5))
        self.assertEqual(self.db.add_attempt(sid), 1)
        self.assertEqual(self.db.add_attempt(sid), 2)
        self.db.finish(sid, db.CLOSED, closed=True, reply_message_id=55)
        done = self.db.get_sighting(sid)
        self.assertEqual((done.state, done.outcome, done.closed, done.attempts), (db.DONE, db.CLOSED, True, 2))
        self.assertIsNone(self.db.next_pending())

    def test_evaluation_round_trip(self):
        self.assertIsNone(self.db.get_evaluation('a'))
        ev = evaluation('a', 0.99)
        self.db.save_evaluation(ev)
        self.assertEqual(self.db.get_evaluation('a'), ev)
        self.db.save_evaluation(evaluation('a', 0.1))
        self.assertEqual(self.db.get_evaluation('a').score, 0.1)

    def test_counts(self):
        self.add(db.WATCHER, 'a', 1, at(28, 15, 0))
        self.add(db.WATCHER, 'a', 2, at(29, 5))
        self.add(db.USERNAMES, 'b', 3, at(29, 14, 59))
        self.add(db.EXPLAIN, 'c', 4, at(29, 8))
        self.add(db.WATCHER, 'old', 5, at(28, 14, 59))
        self.add(db.WATCHER, 'new', 6, at(29, 15, 0))
        self.db.save_evaluation(evaluation('a', when=at(27)))
        self.db.save_evaluation(evaluation('c'))
        self.db.save_evaluation(evaluation('old'))
        self.assertEqual(self.db.counts(at(28, 15), at(29, 15)), (3, 2))
        self.assertEqual(self.db.counts(at(1), at(2)), (0, 0))

    def test_average_seconds(self):
        start, end = at(28, 15), at(29, 15)
        self.assertIsNone(self.db.average_seconds(start, end))
        self.db.save_evaluation(replace(evaluation('a', when=at(28, 15, 0)), seconds=60.0))
        self.db.save_evaluation(replace(evaluation('b', when=at(29, 14, 59)), seconds=90.0))
        self.db.save_evaluation(replace(evaluation('c', when=at(28, 14, 59)), seconds=500.0))
        self.db.save_evaluation(replace(evaluation('d', when=at(29, 15, 0)), seconds=500.0))
        self.assertEqual(self.db.average_seconds(start, end), 75.0)

    def test_settings(self):
        self.assertIsNone(self.db.get_setting('k'))
        self.db.set_setting('k', 'v1')
        self.db.set_setting('k', 'v2')
        self.assertEqual(self.db.get_setting('k'), 'v2')
    def test_signups_are_deduplicated_and_come_last(self):
        self.assertIsNotNone(self.db.add_signup('s1', 'S1', at(29)))
        self.assertIsNone(self.db.add_signup('s1', 'S1', at(29, 13)))
        self.add(db.USERNAMES, 'u1', 1)
        s = self.db.next_pending()
        self.assertEqual(s.user_id, 'u1')
        self.db.finish(s.id, db.REPLIED)
        s = self.db.next_pending()
        self.assertEqual((s.source, s.user_id, s.stream, s.topic, s.message_id), (db.SIGNUP, 's1', None, None, None))
        self.db.finish(s.id, db.BELOW_THRESHOLD)
        self.assertIsNone(self.db.add_signup('s1', 'S1', at(30)))

    def test_trim_signups_skips_the_oldest(self):
        for name in ('s1', 's2', 's3', 's4'):
            self.db.add_signup(name, name.upper(), at(29))
        self.add(db.WATCHER, 'w1', 1)
        self.assertEqual(self.db.trim_signups(2), 2)
        self.assertEqual(self.db.trim_signups(2), 0)
        self.assertEqual([self.db.get_sighting(i).outcome for i in (1, 2, 3, 4)],
                         [db.QUEUE_FULL, db.QUEUE_FULL, None, None])
        self.assertEqual(self.db.get_sighting(5).state, db.PENDING)

    def test_seen_by_watcher(self):
        self.db.add_signup('s1', 'S1', at(29))
        self.assertFalse(self.db.seen_by_watcher('s1'))
        self.add(db.USERNAMES, 's1', 1)
        self.add(db.EXPLAIN, 's1', 2)
        self.assertFalse(self.db.seen_by_watcher('s1'))
        self.add(db.WATCHER, 's1', 3)
        self.assertTrue(self.db.seen_by_watcher('s1'))

    def test_counts_keep_signups_apart(self):
        self.add(db.WATCHER, 'a', 1)
        self.db.add_signup('s1', 'S1', at(29))
        self.db.add_signup('s2', 'S2', at(29))
        self.db.save_evaluation(evaluation('s1'))
        self.assertEqual(self.db.counts(at(29, 0), at(30, 0)), (1, 0))
        self.assertEqual(self.db.counts(at(29, 0), at(30, 0), signups=True), (2, 1))



class PersistenceTest(unittest.TestCase):
    def test_pending_survive_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sub' / 'terminus.sqlite3'
            first = Database(path)
            first.add_sighting(db.WATCHER, 'a', 'A', at(29), 'stream', 'topic', 1)
            first.close()
            second = Database(path)
            self.assertEqual(second.next_pending().user_id, 'a')
            second.close()


    def test_migrates_version_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'terminus.sqlite3'
            conn = sqlite3.connect(path)
            conn.executescript(V1_SIGHTINGS)
            conn.execute("INSERT INTO sightings (user_id, username, source, priority, seen_at, stream, topic, "
                         "message_id, rule, state, outcome, closed, attempts, finished_at, reply_message_id) VALUES "
                         "('a', 'A', 'watcher', 1, '2026-11-29 12:00:00', 's', 't', 7, 'r', 'done', 'closed', 1, 2, "
                         "'2026-11-29 12:01:00', 55)")
            conn.execute("INSERT INTO sightings (user_id, username, source, priority, seen_at, stream, topic, "
                         "message_id) VALUES ('b', 'B', 'usernames', 2, '2026-11-29 12:02:00', 's', '/B', 8)")
            conn.commit()
            conn.close()
            migrated = Database(path)
            self.assertEqual(migrated.conn.execute('PRAGMA user_version').fetchone()[0], db.SCHEMA_VERSION)
            done = migrated.get_sighting(1)
            self.assertEqual((done.user_id, done.source, done.message_id, done.rule, done.outcome, done.closed,
                              done.attempts), ('a', db.WATCHER, 7, 'r', db.CLOSED, True, 2))
            self.assertEqual(migrated.next_pending().user_id, 'b')
            self.assertEqual(migrated.add_signup('c', 'C', at(29)), 3)
            self.assertIsNone(migrated.add_sighting(db.WATCHER, 'a', 'A', at(29), 's', 't', 7))
            indexes = {r[0] for r in migrated.conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' "
                                                          "AND sql IS NOT NULL")}
            self.assertEqual(indexes, {'sightings_queue', 'sightings_seen_at', 'sightings_user',
                                       'evaluations_evaluated_at'})
            migrated.close()
            reopened = Database(path)
            self.assertEqual(reopened.get_sighting(3).source, db.SIGNUP)
            reopened.close()


if __name__ == '__main__':
    unittest.main()
