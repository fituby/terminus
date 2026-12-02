import json
import logging
import sys
from datetime import datetime, timezone

from . import __version__

# Attributes every LogRecord has; anything else was passed with `extra=` and becomes a field.
RESERVED = frozenset(logging.LogRecord('', 0, '', 0, '', None, None).__dict__) | {'message', 'asctime'}

FORMATS = ('json', 'text')


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for Alloy/Loki: time, level, logger, version, msg, the `extra=` fields, exc."""

    def __init__(self, version: str = __version__):
        super().__init__()
        self.version = version

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            'time': datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec='milliseconds')
                    .replace('+00:00', 'Z'),
            'level': record.levelname.lower(),
            'logger': record.name,
            'version': self.version,
            'msg': record.getMessage(),
        }
        if record.threadName not in ('MainThread', None):
            entry['thread'] = record.threadName
        for key, value in record.__dict__.items():
            if key not in RESERVED and not key.startswith('_'):
                entry[key] = value
        if record.exc_info:
            entry['exc'] = self.formatException(record.exc_info)
        elif record.exc_text:
            entry['exc'] = record.exc_text
        if record.stack_info:
            entry['stack'] = self.formatStack(record.stack_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


def setup_logging(level: str, fmt: str) -> None:
    handler = logging.StreamHandler(sys.stderr)
    if fmt == 'json':
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
