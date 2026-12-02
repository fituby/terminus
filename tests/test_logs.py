import json
import logging
import sys
import unittest

from terminus.logs import JsonFormatter


def record(msg, *args, extra=None, exc_info=None):
    logger = logging.getLogger('terminus.test')
    return logger.makeRecord(logger.name, logging.WARNING, __file__, 1, msg, args, exc_info, extra=extra)


class JsonFormatterTest(unittest.TestCase):
    def test_fields(self):
        line = JsonFormatter('1.2.3').format(record('evaluated %s: %.2f', 'bädname', 0.5,
                                             extra={'username': 'bädname', 'score': 0.5, 'close': True}))
        self.assertNotIn('\n', line)
        entry = json.loads(line)
        self.assertEqual(entry['level'], 'warning')
        self.assertEqual(entry['logger'], 'terminus.test')
        self.assertEqual(entry['version'], '1.2.3')
        self.assertEqual(entry['msg'], 'evaluated bädname: 0.50')
        self.assertEqual((entry['username'], entry['score'], entry['close']), ('bädname', 0.5, True))
        self.assertRegex(entry['time'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        self.assertNotIn('args', entry)
        self.assertNotIn('thread', entry)

    def test_exception(self):
        try:
            raise ValueError('boom')
        except ValueError:
            entry = json.loads(JsonFormatter().format(record('failed', exc_info=sys.exc_info())))
        self.assertIn('ValueError: boom', entry['exc'])

    def test_unserializable_extra(self):
        entry = json.loads(JsonFormatter().format(record('x', extra={'error': ValueError('no')})))
        self.assertEqual(entry['error'], 'no')
