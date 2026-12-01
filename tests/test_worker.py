import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from terminus import db
from terminus.config import LiveFlag
from terminus.db import Database
from terminus.lichess import CLOSED, OPEN
from terminus.worker import Worker
from terminus.zulip import ZulipError
from tests.fakes import WATCHER_EMAIL, FakeEvaluator, FakeLichess, FakeZulip, message
from tests.helpers import make_config

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
TOPIC = 'Watcher: Ru'


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.cfg = make_config()
        self.db = Database(':memory:')
        self.zulip = FakeZulip()
        self.lichess = FakeLichess()
        self.evaluator = FakeEvaluator({'BadName': (True, 0.99, 'bad word'), 'Borderline': (True, 0.975, 'maybe'),
                                        'Confident': (False, 0.99, 'odd')})
        self.sleeps = []
        self.worker = None

    def tearDown(self):
        self.db.close()

    def make_worker(self, dry_run=True, can_close=True, suggest_close_threshold=None):
        self.lichess.can_close = can_close
        cfg = replace(self.cfg, dry_run=LiveFlag('DRY_RUN', value=dry_run),
                      suggest_close_threshold=suggest_close_threshold)
        self.worker = Worker(cfg, self.db, self.evaluator, self.zulip, self.lichess, threading.Event(),
                             sleep=self.sleeps.append)
        return self.worker

    def watcher_sighting(self, username='BadName', message_id=500, topic=TOPIC):
        self.zulip.messages[message_id] = message(message_id, 'mod-notify', topic, 'x', sender_email=WATCHER_EMAIL)
        self.db.add_sighting(db.WATCHER, username.lower(), username, NOW, 'mod-notify', topic, message_id,
                             'example-rule')

    def run_pending(self):
        while (s := self.db.next_pending()) is not None:
            self.worker.process(s)

    def outcome(self, sighting_id=1):
        s = self.db.get_sighting(sighting_id)
        return s.state, s.outcome, s.closed

    def test_below_threshold(self):
        self.make_worker()
        self.watcher_sighting('Borderline')
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.BELOW_THRESHOLD, False))
        self.assertEqual(self.lichess.lookups, [])

    def test_model_said_false(self):
        self.make_worker()
        self.watcher_sighting('Confident')
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.BELOW_THRESHOLD)

    def test_suggest_close_band_reacts_without_closing(self):
        self.make_worker(dry_run=False, suggest_close_threshold=0.9)
        self.lichess.accounts.update(borderline=OPEN, badname=OPEN)
        self.watcher_sighting('Borderline', 500)
        self.watcher_sighting('BadName', 501)
        self.run_pending()
        self.assertEqual(self.outcome(1), (db.DONE, db.CLOSE_SUGGESTED, False))
        self.assertEqual(self.outcome(2), (db.DONE, db.CLOSED, True))
        self.assertEqual(self.zulip.reactions, [(500, 'ban')])
        self.assertEqual(self.lichess.closed, ['badname'])
        self.assertEqual(self.zulip.moves, [(501, 'Terminus: closed accounts')])

    def test_suggest_close_band_is_quiet_in_dry_run(self):
        self.make_worker(dry_run=True, suggest_close_threshold=0.9)
        self.lichess.accounts['borderline'] = OPEN
        self.watcher_sighting('Borderline')
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.BELOW_THRESHOLD)
        self.assertEqual((self.zulip.reactions, self.lichess.lookups), ([], []))

    def test_suggest_close_band_skips_closed_missing_and_moved(self):
        self.make_worker(dry_run=False, suggest_close_threshold=0.9)
        self.evaluator.answers.update(Gone=(True, 0.95, 'x'), Moved=(True, 0.95, 'x'))
        self.lichess.accounts.update(borderline=CLOSED, moved=OPEN)
        self.watcher_sighting('Borderline', 500)
        self.watcher_sighting('Gone', 501)
        self.watcher_sighting('Moved', 502)
        self.zulip.messages[502] = replace(self.zulip.messages[502], topic='Watcher: processed')
        self.run_pending()
        self.assertEqual([self.outcome(i)[1] for i in (1, 2, 3)],
                         [db.ALREADY_CLOSED, db.NO_ACCOUNT, db.MESSAGE_MOVED_OR_GONE])
        self.assertEqual((self.zulip.reactions, self.zulip.moves, self.lichess.closed), ([], [], []))

    def test_suggest_threshold_not_below_close_threshold_is_ignored(self):
        self.make_worker(dry_run=False, suggest_close_threshold=0.98)
        self.lichess.accounts['borderline'] = OPEN
        self.watcher_sighting('Borderline')
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.BELOW_THRESHOLD)
        self.assertEqual(self.zulip.reactions, [])

    def test_dry_run_adds_ban_reaction(self):
        self.make_worker(dry_run=True)
        self.lichess.accounts['badname'] = OPEN
        self.watcher_sighting()
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.DRY_RUN_BAN, False))
        self.assertEqual(self.zulip.reactions, [(500, 'ban')])
        self.assertEqual((self.lichess.closed, self.lichess.notes, self.zulip.moves), ([], [], []))
        ev = self.db.get_evaluation('badname')
        self.assertEqual((ev.score, ev.close, ev.found, ev.model), (0.99, True, 'bad word', 'model.gguf'))

    def test_moved_message_is_skipped(self):
        self.make_worker(dry_run=False)
        self.lichess.accounts['badname'] = OPEN
        self.watcher_sighting()
        self.zulip.messages[500] = replace(self.zulip.messages[500], topic='Watcher: processed')
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.MESSAGE_MOVED_OR_GONE)
        self.assertEqual((self.lichess.closed, self.lichess.lookups), ([], ['badname']))

    def test_message_is_checked_last_before_close(self):
        self.make_worker(dry_run=False)
        self.lichess.accounts['badname'] = OPEN
        self.watcher_sighting()
        order = []
        account, message_lookup, close = self.lichess.account, self.zulip.message, self.lichess.close
        self.lichess.account = lambda uid: order.append('account') or account(uid)
        self.zulip.message = lambda mid: order.append('message') or message_lookup(mid)
        self.lichess.close = lambda uid: order.append('close') or close(uid)
        self.run_pending()
        self.assertEqual(order, ['account', 'message', 'close'])

    def test_deleted_message_is_skipped(self):
        self.make_worker(dry_run=False)
        self.lichess.accounts['badname'] = OPEN
        self.watcher_sighting()
        del self.zulip.messages[500]
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.MESSAGE_MOVED_OR_GONE)
        self.assertEqual(self.lichess.closed, [])

    def test_already_closed_in_dry_run_does_nothing(self):
        self.make_worker(dry_run=True)
        self.lichess.accounts['badname'] = CLOSED
        self.watcher_sighting()
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.ALREADY_CLOSED, False))
        self.assertEqual((self.zulip.reactions, self.zulip.moves), ([], []))

    def test_real_close_and_move(self):
        self.make_worker(dry_run=False)
        self.lichess.accounts['badname'] = OPEN
        self.watcher_sighting()
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.CLOSED, True))
        self.assertEqual(self.lichess.closed, ['badname'])
        self.assertEqual(self.lichess.notes, [('badname', 'Closed for username')])
        self.assertEqual(self.zulip.moves, [(500, 'Terminus: closed accounts')])
        self.assertEqual((self.zulip.reactions, self.zulip.sent), ([], []))

    def test_note_failure_does_not_undo_close(self):
        self.make_worker(dry_run=False)
        self.lichess.accounts['badname'] = OPEN
        self.lichess.fail_note = True
        self.watcher_sighting()
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.CLOSED, True))
        self.assertEqual(self.zulip.moves, [(500, 'Terminus: closed accounts')])
        self.assertEqual(self.sleeps, [])

    def test_real_already_closed_is_moved(self):
        self.make_worker(dry_run=False)
        self.lichess.accounts['badname'] = CLOSED
        self.watcher_sighting()
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.ALREADY_CLOSED, False))
        self.assertEqual(self.lichess.closed, [])
        self.assertEqual(self.lichess.notes, [])
        self.assertEqual(self.zulip.moves, [(500, 'Terminus: closed accounts')])

    def test_move_failure_posts_note(self):
        self.make_worker(dry_run=False)
        self.lichess.accounts['badname'] = OPEN
        self.zulip.fail_move = ZulipError('PATCH: HTTP 400', status=400, detail="You don't have permission")
        self.watcher_sighting()
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.MOVE_FAILED, True))
        self.assertEqual(self.zulip.sent, [('mod-notify', TOPIC,
                                            "Couldn't move the message about BadName: You don't have permission")])

    def test_no_token_stays_dry(self):
        self.make_worker(dry_run=False, can_close=False)
        self.lichess.accounts['badname'] = OPEN
        self.watcher_sighting()
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.DRY_RUN_BAN)
        self.assertEqual(self.lichess.closed, [])

    def test_dry_run_file_switch_applies_to_next_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            flag_file = Path(tmp) / 'dry_run'
            flag_file.write_text('1', encoding='utf-8')
            self.lichess.accounts.update(badname=OPEN, other=OPEN)
            self.evaluator.answers['Other'] = (True, 0.995, 'bad')
            self.worker = Worker(replace(self.cfg, dry_run=LiveFlag('DRY_RUN', path=flag_file)), self.db,
                                 self.evaluator, self.zulip, self.lichess, threading.Event(), sleep=self.sleeps.append)
            self.watcher_sighting('BadName', 500)
            self.worker.process(self.db.next_pending())
            flag_file.write_text('0\n', encoding='utf-8')
            self.watcher_sighting('Other', 501)
            self.worker.process(self.db.next_pending())
        self.assertEqual(self.outcome(1)[1], db.DRY_RUN_BAN)
        self.assertEqual(self.outcome(2)[1], db.CLOSED)
        self.assertEqual(self.lichess.closed, ['other'])

    def test_usernames_reply(self):
        self.make_worker()
        self.db.add_sighting(db.USERNAMES, 'badname', 'BadName', NOW, 'usernames-stream', '/BadName', 77)
        self.run_pending()
        self.assertEqual(self.zulip.sent,
                         [('usernames-stream', '/BadName', 'Found: "bad word" — score: 99.0% :ban:')])
        s = self.db.get_sighting(1)
        self.assertEqual((s.outcome, s.closed), (db.REPLIED, False))
        self.assertEqual(self.lichess.lookups, [])

    def test_usernames_reply_suggests_close(self):
        self.make_worker(suggest_close_threshold=0.9)
        self.db.add_sighting(db.USERNAMES, 'borderline', 'Borderline', NOW, 'usernames-stream', '/Borderline', 77)
        self.run_pending()
        self.assertEqual(self.zulip.sent, [('usernames-stream', '/Borderline', 'Found: "maybe" — score: 97.5% :-1:')])

    def test_explain_reply(self):
        self.make_worker()
        self.db.add_sighting(db.EXPLAIN, 'unknownname', 'UnknownName', NOW, 'mod-notify', TOPIC, 78)
        self.run_pending()
        self.assertEqual(self.zulip.sent, [('mod-notify', TOPIC, '[UnknownName](https://lichess.org/@/unknownname?mod):'
                                                                 ' Found: "nothing" — score: 1%')])
        self.assertEqual(self.zulip.removed_reactions, [(78, 'working_on_it')])

    def test_explain_gives_up_and_removes_reaction(self):
        self.make_worker()
        self.evaluator.failures = 5
        self.db.add_sighting(db.EXPLAIN, 'unknownname', 'UnknownName', NOW, 'mod-notify', TOPIC, 78)
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.MODEL_ERROR)
        self.assertEqual(self.zulip.removed_reactions, [(78, 'working_on_it')])

    def test_usernames_reply_does_not_touch_reactions(self):
        self.make_worker()
        self.db.add_sighting(db.USERNAMES, 'badname', 'BadName', NOW, 'usernames-stream', '/BadName', 77)
        self.run_pending()
        self.assertEqual(self.zulip.removed_reactions, [])

    def test_evaluation_is_reused(self):
        self.make_worker()
        self.lichess.accounts['badname'] = OPEN
        self.watcher_sighting('BadName', 500)
        self.watcher_sighting('BadName', 501, topic='Watcher notifications')
        self.db.add_sighting(db.USERNAMES, 'badname', 'BadName', NOW, 'usernames-stream', '/BadName', 77)
        self.run_pending()
        self.assertEqual(self.evaluator.calls, ['BadName'])
        self.assertEqual(self.zulip.reactions, [(500, 'ban'), (501, 'ban')])

    def test_priority_explain_first(self):
        self.make_worker()
        self.db.add_sighting(db.USERNAMES, 'u', 'U', NOW, 'usernames-stream', '/U', 1)
        self.watcher_sighting('W', 2)
        self.db.add_sighting(db.EXPLAIN, 'e', 'E', NOW, 'mod-notify', TOPIC, 3)
        self.run_pending()
        self.assertEqual(self.evaluator.calls, ['E', 'W', 'U'])

    def test_model_error_retries_then_gives_up(self):
        self.make_worker()
        self.evaluator.failures = 5
        self.db.add_sighting(db.USERNAMES, 'badname', 'BadName', NOW, 'usernames-stream', '/BadName', 77)
        self.run_pending()
        self.assertEqual(self.outcome(), (db.DONE, db.MODEL_ERROR, False))
        self.assertEqual(len(self.evaluator.calls), 3)
        self.assertEqual(self.sleeps, [30, 60])

    def test_model_error_then_success(self):
        self.make_worker()
        self.evaluator.failures = 1
        self.db.add_sighting(db.USERNAMES, 'badname', 'BadName', NOW, 'usernames-stream', '/BadName', 77)
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.REPLIED)

    def test_zulip_errors_give_up_eventually(self):
        self.make_worker()
        self.zulip.fail_send = True
        self.db.add_sighting(db.USERNAMES, 'badname', 'BadName', NOW, 'usernames-stream', '/BadName', 77)
        self.run_pending()
        self.assertEqual(self.outcome()[1], db.FAILED)
        self.assertEqual(len(self.sleeps), 5)
        self.assertEqual(self.evaluator.calls, ['BadName'])


if __name__ == '__main__':
    unittest.main()
