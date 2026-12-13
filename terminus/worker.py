import logging
import threading
import time

from .config import Config
from .db import (ALREADY_CLOSED, BELOW_THRESHOLD, CLOSE_SUGGESTED, CLOSED, DRY_RUN_BAN, EXPLAIN, FAILED,
                 MESSAGE_MOVED_OR_GONE, MODEL_ERROR, MOVE_FAILED, NO_ACCOUNT, REPLIED, SEEN_BY_WATCHER, SIGNUP,
                 SWITCHED_OFF, USERNAMES, WATCHER, Database, Evaluation, Sighting, utc_now)
from .lichess import CLOSED as ACCOUNT_CLOSED
from .lichess import MISSING, LichessClient, LichessError
from .llama import Evaluator
from .model import ModelError, should_close, should_suggest_close
from .parsing import same_name
from .replies import closed_reply, explain_reply, move_failed_note, percent, verdict
from .zulip import ZulipClient, ZulipError
from .listener import WORKING_EMOJI

log = logging.getLogger('terminus.worker')

BAN_EMOJI = 'ban'
MOD_NOTE = 'Closed for username'
MAX_MODEL_ATTEMPTS = 3
MAX_ATTEMPTS = 6
MAX_SIGNUP_ATTEMPTS = 2
IDLE_WAIT = 30


def fields(s: Sighting, **more) -> dict:
    """Structured log fields for a job (see logs.JsonFormatter)."""
    return {'source': s.source, 'username': s.username, 'user_id': s.user_id, 'message_id': s.message_id,
            'sighting_id': s.id, **more}


class Worker:
    def __init__(self, cfg: Config, db: Database, evaluator: Evaluator, zulip: ZulipClient, lichess: LichessClient,
                 wake: threading.Event, sleep=time.sleep):
        self.cfg = cfg
        self.db = db
        self.evaluator = evaluator
        self.zulip = zulip
        self.lichess = lichess
        self.wake = wake
        self.sleep = sleep
        self.warned_no_token = False

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            sighting = self.db.next_pending()
            if sighting is None:
                self.wake.wait(IDLE_WAIT)
                self.wake.clear()
                continue
            self.process(sighting)

    def process(self, s: Sighting) -> None:
        try:
            if s.source == SIGNUP and self.skip_signup(s):
                return
            ev = self.evaluation(s)
            if s.source == WATCHER:
                self.watcher(s, ev)
            elif s.source == USERNAMES:
                reply_id = self.zulip.send(s.stream, s.topic, verdict(
                    ev.found, ev.score, ev.close, self.cfg.close_threshold, self.cfg.suggest_close_threshold))
                self.finish(s, ev, REPLIED, reply_message_id=reply_id)
            elif s.source == EXPLAIN:
                reply_id = self.zulip.send(s.stream, s.topic, explain_reply(
                    s.username, s.user_id, ev.found, ev.score, ev.close, self.cfg.close_threshold,
                    self.cfg.lichess_url, self.cfg.suggest_close_threshold))
                self.finish(s, ev, REPLIED, reply_message_id=reply_id)
                self.remove_working_reaction(s)
            elif s.source == SIGNUP:
                self.signup(s, ev)
        except (ModelError, ZulipError, LichessError) as e:
            attempts = self.db.add_attempt(s.id)
            if s.source == SIGNUP:
                limit = MAX_SIGNUP_ATTEMPTS
            else:
                limit = MAX_MODEL_ATTEMPTS if isinstance(e, ModelError) else MAX_ATTEMPTS
            if attempts >= limit:
                log.log(logging.WARNING if s.source == SIGNUP else logging.ERROR,
                        '%s %s: giving up after %d attempts: %s', s.source, s.username, attempts, e,
                        extra=fields(s, attempt=attempts, error=str(e)))
                self.db.finish(s.id, MODEL_ERROR if isinstance(e, ModelError) else FAILED)
                if s.source == EXPLAIN:
                    self.remove_working_reaction(s)
                return
            if s.source == SIGNUP:
                log.info('%s %s: attempt %d failed (%s)', s.source, s.username, attempts, e,
                         extra=fields(s, attempt=attempts, error=str(e)))
                return
            wait = min(600, 30 * 2 ** (attempts - 1))
            log.warning('%s %s: attempt %d failed (%s); retrying in %d s', s.source, s.username, attempts, e, wait,
                        extra=fields(s, attempt=attempts, error=str(e), retry_in=wait))
            self.sleep(wait)

    def remove_working_reaction(self, s: Sighting) -> None:
        try:
            self.zulip.remove_reaction(s.message_id, WORKING_EMOJI)
        except ZulipError as e:
            log.warning('could not remove :%s: from message %d: %s', WORKING_EMOJI, s.message_id, e)

    def evaluation(self, s: Sighting) -> Evaluation:
        ev = self.db.get_evaluation(s.user_id)
        if ev:
            return ev
        answer, sha = self.evaluator.evaluate(s.username)
        ev = Evaluation(user_id=s.user_id, username=s.username, score=answer.score, close=answer.close,
                        found=answer.found, model=self.evaluator.model_name, prompt_sha256=sha,
                        evaluated_at=utc_now(), seconds=answer.seconds)
        self.db.save_evaluation(ev)
        log.info('evaluated %s: close=%s score=%.4f (%.0f s)', s.username, str(ev.close).lower(), ev.score,
                 ev.seconds, extra=fields(s, close=ev.close, score=ev.score, seconds=ev.seconds))
        return ev

    def dry_run(self) -> bool:
        if self.cfg.dry_run.get():
            return True
        if not self.lichess.can_close:
            if not self.warned_no_token:
                log.error('DRY_RUN is 0 but no LICHESS_TOKEN is configured: staying in dry run')
                self.warned_no_token = True
            return True
        return False

    def watcher(self, s: Sighting, ev: Evaluation) -> None:
        if not should_close(ev.close, ev.score, self.cfg.close_threshold):
            if should_suggest_close(ev.close, ev.score, self.cfg.suggest_close_threshold, self.cfg.close_threshold) \
                    and not self.dry_run():
                self.suggest_close(s, ev)
            else:
                self.finish(s, ev, BELOW_THRESHOLD)
            return
        account = self.lichess.account(s.user_id)
        if account.status == MISSING:
            self.finish(s, ev, NO_ACCOUNT)
            return
        dry_run = self.dry_run()
        if not self.message_in_place(s):
            self.finish(s, ev, MESSAGE_MOVED_OR_GONE)
            return
        if account.status == ACCOUNT_CLOSED:
            if dry_run:
                self.finish(s, ev, ALREADY_CLOSED)
            else:
                self.finish(s, ev, ALREADY_CLOSED if self.move(s) else MOVE_FAILED)
            return
        if dry_run:
            self.zulip.add_reaction(s.message_id, BAN_EMOJI)
            self.finish(s, ev, DRY_RUN_BAN)
            return
        # Only reached right after re-checking that the account is open and, last, that the Zulip message is in place.
        self.lichess.close(s.user_id)
        try:
            self.lichess.add_mod_note(s.user_id, MOD_NOTE)
        except LichessError as e:
            log.warning('closed %s but could not add the mod note: %s', s.username, e, extra=fields(s, error=str(e)))
        self.finish(s, ev, CLOSED if self.move(s) else MOVE_FAILED, closed=True)

    def skip_signup(self, s: Sighting) -> bool:
        if self.cfg.susp_signups is None or not self.cfg.susp_signups.get():
            outcome = SWITCHED_OFF
        elif self.db.seen_by_watcher(s.user_id):
            outcome = SEEN_BY_WATCHER
        else:
            return False
        self.db.finish(s.id, outcome)
        log.debug('%s %s: %s', s.source, s.username, outcome, extra=fields(s, outcome=outcome))
        return True

    def signup(self, s: Sighting, ev: Evaluation) -> None:
        if self.db.seen_by_watcher(s.user_id):
            self.finish(s, ev, SEEN_BY_WATCHER)
            return
        close = should_close(ev.close, ev.score, self.cfg.close_threshold)
        if not close and not should_suggest_close(ev.close, ev.score, self.cfg.suggest_close_threshold,
                                                  self.cfg.close_threshold):
            self.finish(s, ev, BELOW_THRESHOLD)
            return
        account = self.lichess.account(s.user_id)
        if account.status == MISSING:
            self.finish(s, ev, NO_ACCOUNT)
            return
        if account.status == ACCOUNT_CLOSED:
            self.finish(s, ev, ALREADY_CLOSED)
            return
        if not close:
            self.finish(s, ev, CLOSE_SUGGESTED, reply_message_id=self.post_signup(s, ev))
            return
        if self.dry_run():
            self.finish(s, ev, DRY_RUN_BAN, reply_message_id=self.post_signup(s, ev))
            return
        self.lichess.close(s.user_id)
        try:
            self.lichess.add_mod_note(s.user_id, MOD_NOTE)
        except LichessError as e:
            log.warning('closed %s but could not add the mod note: %s', s.username, e, extra=fields(s, error=str(e)))
        try:
            reply_id = self.zulip.send(self.cfg.watcher_stream, self.cfg.closed_topic, closed_reply(
                s.username, s.user_id, ev.found, ev.score, self.cfg.lichess_url))
        except ZulipError as e:
            log.warning('closed %s but could not post about it: %s', s.username, e, extra=fields(s, error=str(e)))
            reply_id = None
        self.finish(s, ev, CLOSED, closed=True, reply_message_id=reply_id)

    def post_signup(self, s: Sighting, ev: Evaluation) -> int | None:
        return self.zulip.send(self.cfg.watcher_stream, self.cfg.susp_signups_topic, explain_reply(
            s.username, s.user_id, ev.found, ev.score, ev.close, self.cfg.close_threshold, self.cfg.lichess_url,
            self.cfg.suggest_close_threshold))

    def suggest_close(self, s: Sighting, ev: Evaluation) -> None:
        account = self.lichess.account(s.user_id)
        if account.status == MISSING:
            self.finish(s, ev, NO_ACCOUNT)
        elif account.status == ACCOUNT_CLOSED:
            self.finish(s, ev, ALREADY_CLOSED)
        elif not self.message_in_place(s):
            self.finish(s, ev, MESSAGE_MOVED_OR_GONE)
        else:
            self.zulip.add_reaction(s.message_id, BAN_EMOJI)
            self.finish(s, ev, CLOSE_SUGGESTED)

    def message_in_place(self, s: Sighting) -> bool:
        current = self.zulip.message(s.message_id)
        return current is not None and same_name(current.topic, s.topic) and same_name(current.stream, s.stream)

    def move(self, s: Sighting) -> bool:
        try:
            self.zulip.move(s.message_id, self.cfg.closed_topic)
            return True
        except ZulipError as e:
            log.warning('could not move message %d about %s: %s', s.message_id, s.username, e)
            try:
                self.zulip.send(s.stream, s.topic, move_failed_note(s.username, e.detail))
            except ZulipError as note_error:
                log.warning('could not post the move-failed note: %s', note_error)
            return False

    def finish(self, s: Sighting, ev: Evaluation, outcome: str, closed: bool = False,
               reply_message_id: int | None = None) -> None:
        self.db.finish(s.id, outcome, closed=closed, reply_message_id=reply_message_id)
        log.info('%s %s: %s (close=%s, score %s%s)', s.source, s.username, outcome, str(ev.close).lower(),
                 percent(ev.score), '' if s.message_id is None else f', message {s.message_id}',
                 extra=fields(s, outcome=outcome, close=ev.close, score=ev.score, closed=closed))
