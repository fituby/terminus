import logging
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from . import __version__
from .config import Config
from .db import EXPLAIN, REPLIED, USERNAMES, WATCHER, Database, utc_now
from .lichess import MISSING, LichessClient, LichessError
from .parsing import (Command, commands_allowed, is_new_usernames_topic, is_watcher_topic, mention_pattern,
                      parse_command, parse_watcher, same_name, user_id, usernames_topic_name)
from .replies import explain_reply, lichess_unavailable_reply, no_account_reply, status_reply
from .zulip import EventQueue, Me, Message, ZulipClient, ZulipError

WORKING_EMOJI = 'working_on_it'

log = logging.getLogger('terminus.listener')

CATCH_UP_PAGE = 1000
CATCH_UP_LIMIT = 5000
STATUS_PERIOD = timedelta(hours=24)


class Listener:
    def __init__(self, cfg: Config, db: Database, zulip: ZulipClient, lichess: LichessClient, me: Me,
                 wake: threading.Event, sleep=time.sleep):
        self.cfg = cfg
        self.db = db
        self.zulip = zulip
        self.lichess = lichess
        self.me = me
        self.wake = wake
        self.sleep = sleep
        self.mention = mention_pattern(me.full_name, me.user_id)
        self.last_message_id = 0

    def run(self, stop: threading.Event) -> None:
        queue: EventQueue | None = None
        failures = 0
        while not stop.is_set():
            try:
                if queue is None:
                    queue = self.zulip.register()
                    if self.last_message_id:
                        self.catch_up(queue.max_message_id)
                    else:
                        self.last_message_id = queue.max_message_id
                    log.info('listening to Zulip as %s', self.me.full_name)
                for event in self.zulip.events(queue.queue_id, queue.last_event_id):
                    queue = replace(queue, last_event_id=max(queue.last_event_id, event['id']))
                    if event.get('type') == 'message':
                        message = Message.from_api(event['message'])
                        if message:
                            self.safe_handle(message)
                failures = 0
            except ZulipError as e:
                if e.code == 'BAD_EVENT_QUEUE_ID':
                    log.info('Zulip event queue expired; registering a new one')
                    queue = None
                    continue
                failures += 1
                wait = min(300, 5 * 2 ** min(failures, 6))
                log.warning('Zulip error (%s); retrying in %d s', e, wait)
                self.sleep(wait)

    def catch_up(self, until_id: int) -> None:
        handled = 0
        while handled < CATCH_UP_LIMIT and self.last_message_id < until_id:
            batch = [m for m in self.zulip.messages_after(self.last_message_id, CATCH_UP_PAGE) if m.id <= until_id]
            if not batch:
                break
            for message in batch:
                self.safe_handle(message)
            handled += len(batch)
            self.last_message_id = max(self.last_message_id, batch[-1].id)
        if handled:
            log.info('caught up on %d message(s) missed while the event queue was down', handled)

    def safe_handle(self, message: Message) -> None:
        try:
            self.handle(message)
        except Exception:
            log.exception('failed to handle message %d', message.id)

    def handle(self, message: Message) -> None:
        if message.id <= self.last_message_id:
            return
        self.last_message_id = message.id
        if message.sender_id == self.me.user_id:
            return
        cfg = self.cfg
        seen_at = datetime.fromtimestamp(message.timestamp, timezone.utc)
        if (same_name(message.stream, cfg.watcher_stream) and same_name(message.sender_email, cfg.watcher_sender_email)
                and is_watcher_topic(message.topic, cfg)):
            match = parse_watcher(message.content)
            if match:
                self.enqueue(WATCHER, match.user_id, match.username, seen_at, message, match.rule)
            return
        if same_name(message.stream, cfg.usernames_stream) and is_new_usernames_topic(message.topic, message.content):
            name = usernames_topic_name(message.topic)
            self.enqueue(USERNAMES, user_id(name), name, seen_at, message)
            return
        if commands_allowed(message.stream, cfg):
            command = parse_command(message.content, self.mention)
            if command:
                self.command(command, message, seen_at)

    def enqueue(self, source: str, uid: str, username: str, seen_at: datetime, message: Message,
                rule: str | None = None) -> bool:
        sighting_id = self.db.add_sighting(source, uid, username, seen_at, message.stream, message.topic,
                                           message.id, rule)
        if sighting_id:
            log.info('queued %s %s (message %d%s)', source, username, message.id, f', rule {rule}' if rule else '',
                     extra={'source': source, 'username': username, 'user_id': uid, 'message_id': message.id,
                            'sighting_id': sighting_id, 'rule': rule})
            self.wake.set()
        return sighting_id is not None

    def command(self, command: Command, message: Message, seen_at: datetime) -> None:
        if command.kind == 'status':
            start = utc_now() - STATUS_PERIOD
            seen, evaluated = self.db.counts(start)
            dry_run = self.cfg.dry_run.get() or not self.lichess.can_close
            signups = None
            if self.cfg.susp_signups is not None:
                signups = (*self.db.counts(start, signups=True), self.cfg.susp_signups.get())
            self.reply(message, status_reply(seen, evaluated, dry_run, self.db.average_seconds(start), __version__,
                                             signups))
            return
        uid = command.user_id
        ev = self.db.get_evaluation(uid)
        if ev:
            sighting_id = self.db.add_sighting(EXPLAIN, uid, ev.username, seen_at, message.stream, message.topic,
                                               message.id)
            reply_id = self.reply(message, explain_reply(ev.username, uid, ev.found, ev.score, ev.close,
                                                         self.cfg.close_threshold, self.cfg.lichess_url,
                                                         self.cfg.suggest_close_threshold))
            if sighting_id:
                self.db.finish(sighting_id, REPLIED, reply_message_id=reply_id)
            return
        try:
            account = self.lichess.account(uid)
        except LichessError as e:
            log.warning('explain %s: %s', command.username, e)
            self.reply(message, lichess_unavailable_reply(command.username))
            return
        if account.status == MISSING:
            self.reply(message, no_account_reply(command.username))
            return
        if self.enqueue(EXPLAIN, uid, account.username, seen_at, message):
            try:
                self.zulip.add_reaction(message.id, WORKING_EMOJI)
            except ZulipError as e:
                log.warning('could not add :%s: to message %d: %s', WORKING_EMOJI, message.id, e)

    def reply(self, message: Message, content: str) -> int | None:
        try:
            return self.zulip.send(message.stream, message.topic, content)
        except ZulipError as e:
            log.warning('could not reply in %s > %s: %s', message.stream, message.topic, e)
            return None
