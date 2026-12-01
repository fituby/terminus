from terminus.lichess import CLOSED, MISSING, OPEN, Account, LichessError
from terminus.model import Answer, ModelError
from terminus.zulip import EventQueue, Me, Message, ZulipError

ME = Me(user_id=101, full_name='Terminus', email='terminus-bot@zulip.example.org')
WATCHER_EMAIL = 'watcher-bot@zulip.example.org'


def message(id, stream, topic, content, sender_email='mod@zulip.example.org', sender_id=7, timestamp=1764460800):
    return Message(id=id, stream=stream, topic=topic, sender_id=sender_id, sender_email=sender_email,
                   content=content, timestamp=timestamp)


class FakeZulip:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []
        self.reactions: list[tuple[int, str]] = []
        self.removed_reactions: list[tuple[int, str]] = []
        self.moves: list[tuple[int, str]] = []
        self.messages: dict[int, Message] = {}
        self.fail_send = False
        self.fail_move: ZulipError | None = None
        self.registered = 0
        self.event_batches: list = []
        self.history: list[Message] = []
        self.max_message_id = 1000
        self.next_id = 5000

    def me(self):
        return ME

    def register(self):
        self.registered += 1
        return EventQueue(queue_id=f'q{self.registered}', last_event_id=-1, max_message_id=self.max_message_id)

    def events(self, queue_id, last_event_id):
        if not self.event_batches:
            raise StopIteration
        batch = self.event_batches.pop(0)
        if isinstance(batch, Exception):
            raise batch
        return batch

    def messages_after(self, anchor, count=1000):
        return [m for m in self.history if m.id > anchor][:count]

    def message(self, message_id):
        return self.messages.get(message_id)

    def send(self, stream, topic, content):
        if self.fail_send:
            raise ZulipError('POST /messages: HTTP 500', status=500)
        self.sent.append((stream, topic, content))
        self.next_id += 1
        return self.next_id

    def add_reaction(self, message_id, emoji_name):
        self.reactions.append((message_id, emoji_name))

    def remove_reaction(self, message_id, emoji_name):
        self.removed_reactions.append((message_id, emoji_name))

    def move(self, message_id, topic):
        if self.fail_move:
            raise self.fail_move
        self.moves.append((message_id, topic))
        old = self.messages[message_id]
        self.messages[message_id] = Message(old.id, old.stream, topic, old.sender_id, old.sender_email, old.content,
                                            old.timestamp)


class FakeLichess:
    def __init__(self, can_close=True):
        self.accounts: dict[str, str] = {}
        self.closed: list[str] = []
        self.notes: list[tuple[str, str]] = []
        self.fail_note = False
        self.lookups: list[str] = []
        self.can_close = can_close
        self.fail = False

    def account(self, user_id):
        self.lookups.append(user_id)
        if self.fail:
            raise LichessError('GET /api/user: timeout')
        status = self.accounts.get(user_id, MISSING)
        return Account(status, user_id.title() if status != MISSING else user_id)

    def close(self, user_id):
        if self.accounts.get(user_id) != OPEN:
            raise LichessError('not open')
        self.closed.append(user_id)
        self.accounts[user_id] = CLOSED

    def add_mod_note(self, user_id, text):
        if self.fail_note:
            raise LichessError('POST /api/user/x/note: HTTP 500')
        self.notes.append((user_id, text))


class FakeEvaluator:
    model_name = 'model.gguf'

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls: list[str] = []
        self.failures = 0

    def evaluate(self, username):
        self.calls.append(username)
        if self.failures:
            self.failures -= 1
            raise ModelError('llama-server not responding')
        close, score, found = self.answers.get(username, (False, 0.01, 'nothing'))
        return Answer(close=close, found=found, score=score, seconds=1.5), 'f' * 64
