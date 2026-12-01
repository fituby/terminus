import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

from terminus import db
from terminus.db import Database, Evaluation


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

    def test_day_counts(self):
        self.add(db.WATCHER, 'a', 1, at(29, 0, 0))
        self.add(db.WATCHER, 'a', 2, at(29, 5))
        self.add(db.USERNAMES, 'b', 3, at(29, 23, 59))
        self.add(db.EXPLAIN, 'c', 4, at(29, 8))
        self.add(db.WATCHER, 'old', 5, at(28, 23, 59))
        self.add(db.WATCHER, 'new', 6, at(30, 0, 0))
        self.db.save_evaluation(evaluation('a', when=at(27)))
        self.db.save_evaluation(evaluation('c'))
        self.db.save_evaluation(evaluation('old'))
        self.assertEqual(self.db.day_counts(date(2026, 11, 29)), (3, 2))
        self.assertEqual(self.db.day_counts(date(2026, 11, 1)), (0, 0))

    def test_average_seconds(self):
        day = date(2026, 11, 29)
        self.assertIsNone(self.db.average_seconds(day))
        self.db.save_evaluation(replace(evaluation('a', when=at(29, 0, 0)), seconds=60.0))
        self.db.save_evaluation(replace(evaluation('b', when=at(29, 23, 59)), seconds=90.0))
        self.db.save_evaluation(replace(evaluation('c', when=at(28, 23, 59)), seconds=500.0))
        self.db.save_evaluation(replace(evaluation('d', when=at(30, 0, 0)), seconds=500.0))
        self.assertEqual(self.db.average_seconds(day), 75.0)

    def test_settings(self):
        self.assertIsNone(self.db.get_setting('k'))
        self.db.set_setting('k', 'v1')
        self.db.set_setting('k', 'v2')
        self.assertEqual(self.db.get_setting('k'), 'v2')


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


if __name__ == '__main__':
    unittest.main()
