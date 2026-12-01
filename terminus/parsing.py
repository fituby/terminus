import re
from dataclasses import dataclass

from .config import Config

USERNAME = r'[A-Za-z0-9_-]{2,30}'

WATCHER_FORMATS = (
    re.compile(rf'(?P<rule>\S[^\n]*?) rule: \[(?P<name>{USERNAME})\]'
               rf'\(https://lichess\.org/@/(?P<id>{USERNAME})\?mod\)'),
    re.compile(rf'Rule (?P<rule>\S[^\n]*?) match: \[(?P<name>{USERNAME})\]'
               rf'\(https://lichess\.org/@/(?P<id>{USERNAME})\?mod\)\s*(?:\n.*)?', re.S),
)

USERNAMES_TOPIC = re.compile(rf'/({USERNAME})')
USERNAMES_FIRST_MESSAGE = 'created on: '

NAME_PREFIX = r'(?:(?:(?:https?://)?(?:www\.)?lichess\.org)?/@/|/|@)?'
EXPLAIN_TARGET = re.compile(
    rf'\s+(?:\[{NAME_PREFIX}({USERNAME})\]|<?{NAME_PREFIX}({USERNAME})(?![A-Za-z0-9_:-]))', re.I)


@dataclass(frozen=True)
class WatcherMatch:
    rule: str
    username: str
    user_id: str


@dataclass(frozen=True)
class Command:
    kind: str
    username: str = ''

    @property
    def user_id(self) -> str:
        return user_id(self.username)


def user_id(username: str) -> str:
    return username.lower()


def same_name(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


def parse_watcher(content: str) -> WatcherMatch | None:
    for pattern in WATCHER_FORMATS:
        m = pattern.fullmatch(content.strip())
        if m:
            return WatcherMatch(rule=m['rule'], username=m['name'], user_id=user_id(m['id']))
    return None


def is_watcher_topic(topic: str, cfg: Config) -> bool:
    if same_name(topic, cfg.watcher_processed_topic) or same_name(topic, cfg.closed_topic):
        return False
    if same_name(topic, cfg.watcher_topic):
        return True
    return topic.strip().casefold().startswith((cfg.watcher_topic_prefix + ': ').casefold())


def usernames_topic_name(topic: str) -> str | None:
    m = USERNAMES_TOPIC.fullmatch(topic.strip())
    return m[1] if m else None


def is_new_usernames_topic(topic: str, content: str) -> bool:
    return usernames_topic_name(topic) is not None and content.startswith(USERNAMES_FIRST_MESSAGE)


def commands_allowed(stream: str, cfg: Config) -> bool:
    return same_name(stream, cfg.usernames_stream) or same_name(stream, cfg.watcher_stream)


def mention_pattern(bot_name: str, bot_user_id: int) -> re.Pattern:
    return re.compile(rf'@_?\*\*{re.escape(bot_name)}(?:\|{bot_user_id})?\*\*', re.I)


def parse_command(content: str, mention: re.Pattern) -> Command | None:
    for m in mention.finditer(content):
        rest = content[m.end():]
        word = re.match(r'\s+(explain|status)(?![A-Za-z0-9_-])', rest, re.I)
        if not word:
            continue
        kind = word[1].lower()
        if kind == 'status':
            return Command('status')
        target = EXPLAIN_TARGET.match(rest, word.end())
        if target:
            return Command('explain', target[1] or target[2])
    return None
