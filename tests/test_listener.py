import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from terminus import db
from terminus.config import LiveFlag
from terminus.db import Database, Evaluation
from terminus.lichess import CLOSED, OPEN
from terminus.listener import Listener
from terminus.zulip import ZulipError
from tests.fakes import ME, WATCHER_EMAIL, FakeLichess, FakeZulip, message
from tests.helpers import make_config

WATCHER_LINE = 'example-rule rule: [ExampleUser](https://lichess.org/@/exampleuser?mod)'


class ListenerTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config()
        self.db = Database(':memory:')
        self.zulip = FakeZulip()
        self.lichess = FakeLichess()
        self.wake = threading.Event()
        self.listener = Listener(self.cfg, self.db, self.zulip, self.lichess, ME, self.wake, sleep=lambda s: None)
        self.next_id = 100

    def tearDown(self):
        self.db.close()

    def feed(self, stream, topic, content, **kwargs):
        self.next_id += 1
        m = message(self.next_id, stream, topic, content, **kwargs)
        self.listener.handle(m)
        return m

    def pending(self):
        found = []
        while (s := self.db.next_pending()) is not None:
            found.append(s)
            self.db.finish(s.id, db.REPLIED)
        return found

    def test_watcher_message_is_queued(self):
        m = self.feed('mod-notify', 'Watcher: Ru', WATCHER_LINE, sender_email=WATCHER_EMAIL)
        [s] = self.pending()
        self.assertEqual((s.source, s.user_id, s.username, s.rule, s.message_id, s.topic),
                         (db.WATCHER, 'exampleuser', 'ExampleUser', 'example-rule', m.id, 'Watcher: Ru'))
        self.assertEqual(s.seen_at, datetime.fromtimestamp(m.timestamp, timezone.utc))
        self.assertTrue(self.wake.is_set())

    def test_watcher_messages_ignored(self):
        self.feed('mod-notify', 'Watcher: Ru', WATCHER_LINE)
        self.feed('mod-notify', 'Watcher: processed', WATCHER_LINE, sender_email=WATCHER_EMAIL)
        self.feed('mod-notify', 'general', WATCHER_LINE, sender_email=WATCHER_EMAIL)
        self.feed('other', 'Watcher: Ru', WATCHER_LINE, sender_email=WATCHER_EMAIL)
        self.feed('mod-notify', 'Watcher: Ru', 'Notice: rule `x` has expired', sender_email=WATCHER_EMAIL)
        self.feed('mod-notify', 'Watcher: Ru', 'team-rule rule: /team/bad-team', sender_email=WATCHER_EMAIL)
        self.assertEqual(self.pending(), [])
        self.assertFalse(self.wake.is_set())

    def test_new_usernames_topic_is_queued(self):
        self.feed('usernames-stream', '/ExampleName', 'created on: 2026-11-20, 3 games')
        self.feed('usernames-stream', '/ExampleName', '/poll Close?\n🔨 Yes\n🍃 No')
        self.feed('usernames-stream', 'general', 'created on: 2026-11-20, 3 games')
        [s] = self.pending()
        self.assertEqual((s.source, s.user_id, s.username, s.topic), (db.USERNAMES, 'examplename', 'ExampleName',
                                                                       '/ExampleName'))

    def test_own_and_old_messages_are_ignored(self):
        self.feed('usernames-stream', '/Mine', 'created on: 2026-11-20, 3 games', sender_id=ME.user_id)
        self.listener.handle(message(50, 'usernames-stream', '/Old', 'created on: 2026-11-20, 3 games'))
        self.assertEqual(self.pending(), [])

    def test_status(self):
        self.db.add_sighting(db.WATCHER, 'a', 'A', datetime.now(timezone.utc), 's', 't', 1)
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        [(stream, topic, content)] = self.zulip.sent
        self.assertEqual((stream, topic), ('usernames-stream', 'general'))
        self.assertEqual(content, 'Last 24 h: 1 account seen, 0 evaluated / dry run / version dev')

    def test_status_counts_the_last_24_hours(self):
        now = datetime.now(timezone.utc)
        self.db.add_sighting(db.WATCHER, 'old', 'Old', now - timedelta(hours=24, minutes=1), 's', 't', 1)
        self.db.add_sighting(db.WATCHER, 'recent', 'Recent', now - timedelta(hours=23, minutes=59), 's', 't', 2)
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        self.assertTrue(self.zulip.sent[0][2].startswith('Last 24 h: 1 account seen, 0 evaluated'))

    def test_status_with_signups(self):
        now = datetime.now(timezone.utc)
        self.db.add_sighting(db.WATCHER, 'a', 'A', now, 's', 't', 1)
        self.db.add_signup('s1', 'S1', now)
        self.db.add_signup('s2', 'S2', now)
        self.db.save_evaluation(Evaluation('s1', 'S1', 0.1, False, 'x', 'model.gguf', 'f' * 64, now, 8.0))
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        self.assertNotIn('suspicious', self.zulip.sent[0][2])
        self.listener.cfg = replace(self.cfg, susp_signups=LiveFlag('SUSP_SIGNUPS', value=True))
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        self.assertIn('1 account seen, 0 evaluated (avg 8 s); suspicious signups: 2 seen, 1 evaluated / dry run',
                      self.zulip.sent[1][2])

    def test_status_with_average(self):
        now = datetime.now(timezone.utc)
        self.db.save_evaluation(Evaluation('a', 'A', 0.1, False, 'x', 'model.gguf', 'f' * 64, now, 70.0))
        self.db.save_evaluation(Evaluation('b', 'B', 0.1, False, 'x', 'model.gguf', 'f' * 64, now, 81.0))
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        self.assertIn('evaluated (avg 76 s) / dry run / version dev', self.zulip.sent[0][2])

    def test_status_without_dry_run(self):
        self.listener.cfg = replace(self.cfg, dry_run=LiveFlag('DRY_RUN', value=False))
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        self.assertNotIn('dry run', self.zulip.sent[0][2])
        self.lichess.can_close = False
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        self.assertIn(' / dry run / ', self.zulip.sent[1][2])

    def test_commands_in_any_topic_of_both_streams(self):
        self.feed('mod-notify', 'general', '@**Terminus** status')
        self.feed('mod-notify', 'Watcher: processed', '@**Terminus** status')
        self.feed('other', 'x', '@**Terminus** status')
        self.feed('usernames-stream', 'anything', '@**Terminus** status')
        self.assertEqual([s[:2] for s in self.zulip.sent], [('mod-notify', 'general'),
                                                           ('mod-notify', 'Watcher: processed'),
                                                           ('usernames-stream', 'anything')])

    def test_watcher_messages_in_other_topics_are_still_ignored(self):
        self.feed('mod-notify', 'general', WATCHER_LINE, sender_email=WATCHER_EMAIL)
        self.assertEqual(self.pending(), [])

    def test_explain_cached(self):
        self.db.save_evaluation(Evaluation('badname', 'BadName', 0.99, True, 'bad word', 'model.gguf', 'f' * 64,
                                           datetime.now(timezone.utc), 30.0))
        m = self.feed('usernames-stream', '/Other', '@**Terminus** explain https://lichess.org/@/BADNAME')
        [(_, topic, content)] = self.zulip.sent
        self.assertEqual(topic, '/Other')
        self.assertEqual(content, '[BadName](https://lichess.org/@/badname?mod): Found: "bad word" — score: 99.0% :ban:')
        self.assertEqual(self.lichess.lookups, [])
        self.assertEqual(self.zulip.reactions, [])
        self.assertIsNone(self.db.next_pending())
        seen_at = datetime.fromtimestamp(m.timestamp, timezone.utc)
        self.assertEqual(self.db.counts(seen_at, seen_at + timedelta(seconds=1)), (1, 1))

    def test_explain_uncached_existing_account_is_queued(self):
        self.lichess.accounts['newname'] = CLOSED
        self.feed('mod-notify', 'Watcher: Ru', '@**Terminus** explain /NewName')
        self.assertEqual(self.zulip.sent, [])
        self.assertEqual(self.zulip.reactions, [(self.next_id, 'working_on_it')])
        [s] = self.pending()
        self.assertEqual((s.source, s.user_id, s.username, s.stream, s.topic),
                         (db.EXPLAIN, 'newname', 'Newname', 'mod-notify', 'Watcher: Ru'))
        self.assertTrue(self.wake.is_set())

    def test_explain_missing_account(self):
        self.feed('usernames-stream', '/X', '@**Terminus** explain Nobody')
        self.assertEqual(self.zulip.sent[0][2], 'No Lichess account: Nobody')
        self.assertEqual(self.zulip.reactions, [])
        self.assertEqual(self.pending(), [])

    def test_explain_when_lichess_is_down(self):
        self.lichess.fail = True
        self.feed('usernames-stream', '/X', '@**Terminus** explain Somebody')
        self.assertIn("Couldn't check Lichess for Somebody", self.zulip.sent[0][2])
        self.assertEqual(self.pending(), [])

    def test_reply_failure_does_not_crash(self):
        self.zulip.fail_send = True
        self.feed('usernames-stream', 'general', '@**Terminus** status')
        self.assertEqual(self.zulip.sent, [])


class ListenerRunTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config()
        self.db = Database(':memory:')
        self.zulip = FakeZulip()
        self.listener = Listener(self.cfg, self.db, self.zulip, FakeLichess(), ME, threading.Event(),
                                 sleep=lambda s: None)

    def tearDown(self):
        self.db.close()

    def run_until_done(self):
        with self.assertRaises(StopIteration):
            self.listener.run(threading.Event())

    def event(self, event_id, m):
        return {'id': event_id, 'type': 'message', 'message': {
            'id': m.id, 'type': 'stream', 'display_recipient': m.stream, 'subject': m.topic,
            'sender_id': m.sender_id, 'sender_email': m.sender_email, 'content': m.content,
            'timestamp': m.timestamp}}

    def test_starts_from_now_and_handles_events(self):
        new = message(1001, 'usernames-stream', '/NewOne', 'created on: 2026-11-20, 3 games')
        self.zulip.history = [message(999, 'usernames-stream', '/OldOne', 'created on: 2026-11-20, 3 games')]
        self.zulip.event_batches = [[{'id': 0, 'type': 'heartbeat'}], [self.event(1, new)]]
        self.run_until_done()
        self.assertEqual(self.db.next_pending().username, 'NewOne')
        self.assertEqual(self.zulip.registered, 1)

    def test_expired_queue_catches_up_without_duplicates(self):
        first = message(1001, 'usernames-stream', '/First', 'created on: 2026-11-20, 3 games')
        missed = message(1002, 'usernames-stream', '/Missed', 'created on: 2026-11-20, 3 games')
        after = message(1003, 'usernames-stream', '/After', 'created on: 2026-11-20, 3 games')
        self.zulip.history = [first, missed, after]
        expired = ZulipError('GET /events: HTTP 400 Bad event queue id', code='BAD_EVENT_QUEUE_ID', status=400)

        def register_later():
            self.zulip.max_message_id = 1002
            return original_register()

        original_register = self.zulip.register
        self.zulip.event_batches = [[self.event(1, first)], expired, [self.event(1, after), self.event(2, after)]]
        self.zulip.register = lambda: register_later() if self.zulip.registered else original_register()
        self.run_until_done()
        names = []
        while (s := self.db.next_pending()) is not None:
            names.append(s.username)
            self.db.finish(s.id, db.REPLIED)
        self.assertEqual(names, ['First', 'Missed', 'After'])
        self.assertEqual(self.zulip.registered, 2)

    def test_network_errors_are_retried(self):
        new = message(1001, 'usernames-stream', '/NewOne', 'created on: 2026-11-20, 3 games')
        self.zulip.event_batches = [ZulipError('GET /events: timeout'), [self.event(1, new)]]
        self.run_until_done()
        self.assertEqual(self.db.next_pending().username, 'NewOne')
        self.assertEqual(self.zulip.registered, 1)


if __name__ == '__main__':
    unittest.main()
