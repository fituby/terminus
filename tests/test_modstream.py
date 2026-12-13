import io
import json
import logging
import threading
import unittest
import urllib.error
from dataclasses import replace

from terminus import db, modstream
from terminus.db import Database
from terminus.modstream import ModStream
from tests.helpers import make_config


class Flag:
    def __init__(self, value=True):
        self.value = value

    def get(self):
        return self.value


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Response:
    def __init__(self, lines, on_line=None):
        self.lines = lines
        self.on_line = on_line

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for line in self.lines:
            if self.on_line:
                self.on_line(line)
            yield line


def signup(username, susp_ip=True):
    return (json.dumps({'t': 'signup', 'username': username, 'email': 'x@example.org', 'ip': '192.0.2.1',
                        'suspIp': susp_ip, 'userAgent': 'ua', 'fingerPrint': None}) + '\n').encode()


def http_error(code):
    return urllib.error.HTTPError('https://lichess.org/api/stream/mod', code, 'error', {}, io.BytesIO(b''))


class ModStreamTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        logger = logging.getLogger('terminus.modstream')
        quiet = logging.NullHandler()
        logger.addHandler(quiet)
        logger.propagate = False
        self.addCleanup(setattr, logger, 'propagate', True)
        self.addCleanup(logger.removeHandler, quiet)
        self.flag = Flag()
        self.cfg = replace(make_config(), susp_signups=self.flag, susp_signups_topic='Suspicious signups',
                           susp_signups_max_queue=3)
        self.db = Database(':memory:')
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.clock = Clock()
        self.results = []
        self.requests = []
        self.stream = ModStream(self.cfg, self.db, self.wake, opener=self.open, clock=self.clock)

    def tearDown(self):
        self.db.close()

    def open(self, request, timeout):
        self.requests.append((request.full_url, request.get_header('Authorization'), timeout))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def pending(self):
        found = []
        while (s := self.db.next_pending()) is not None:
            found.append(s.username)
            self.db.finish(s.id, db.BELOW_THRESHOLD)
        return found

    def test_queues_only_suspicious_signups(self):
        self.results.append(Response([
            signup('SuspOne'), b'\n', signup('Normal', susp_ip=False), b'{"t": "teamCreate", "name": "x"}\n',
            b'not json\n', signup('bad name!'), signup('SuspOne'), signup('SuspTwo')]))
        self.assertEqual(self.stream.read(self.stop), modstream.RECONNECT_WAIT)
        self.assertEqual(self.requests, [('https://lichess.org/api/stream/mod', 'Bearer lip_token',
                                          modstream.READ_TIMEOUT)])
        self.assertEqual(self.pending(), ['SuspOne', 'SuspTwo'])
        self.assertTrue(self.wake.is_set())
        s = self.db.get_sighting(1)
        self.assertEqual((s.source, s.user_id, s.message_id), (db.SIGNUP, 'suspone', None))

    def test_repeated_signup_is_queued_once(self):
        self.results.append(Response([signup('SuspOne'), signup('suspone')]))
        self.stream.read(self.stop)
        self.assertEqual(self.pending(), ['SuspOne'])
        self.results.append(Response([signup('SuspOne')]))
        self.stream.read(self.stop)
        self.assertEqual(self.pending(), [])

    def test_stops_reading_when_switched_off(self):
        def switch_off(line):
            if b'Second' in line:
                self.flag.value = False
        self.results.append(Response([signup('First'), signup('Second'), signup('Third')], on_line=switch_off))
        with self.assertLogs('terminus.modstream', 'INFO') as logs:
            self.assertEqual(self.stream.read(self.stop), 0)
        self.assertIn('stopped reading', logs.output[-1])
        self.assertEqual(self.pending(), ['First'])

    def test_full_queue_skips_the_oldest_and_warns_once_an_hour(self):
        self.results.append(Response([signup(f'Name{i}') for i in range(5)]))
        with self.assertLogs('terminus.modstream', 'WARNING') as logs:
            self.stream.read(self.stop)
        self.assertEqual(len(logs.output), 1)
        self.assertIn('queue full (3), skipped 1', logs.output[0])
        self.clock.now += modstream.QUEUE_FULL_REPORT_INTERVAL
        self.results.append(Response([signup('Name5')]))
        with self.assertLogs('terminus.modstream', 'WARNING') as logs:
            self.stream.read(self.stop)
        self.assertIn('skipped 2', logs.output[0])
        self.assertEqual(self.pending(), ['Name3', 'Name4', 'Name5'])
        self.assertEqual([self.db.get_sighting(i).outcome for i in (1, 2, 3)], [db.QUEUE_FULL] * 3)

    def test_refused_token_is_logged_once_a_day(self):
        self.results.extend([http_error(403), http_error(403), http_error(401)])
        with self.assertLogs('terminus.modstream', 'ERROR') as logs:
            self.assertEqual(self.stream.read(self.stop), modstream.REFUSED_WAIT)
        self.assertIn('Admin permission', logs.output[0])
        self.clock.now += modstream.REFUSED_WAIT
        with self.assertNoLogs('terminus.modstream', 'ERROR'):
            self.stream.read(self.stop)
        self.clock.now += modstream.REPORT_INTERVAL
        with self.assertLogs('terminus.modstream', 'ERROR') as logs:
            self.stream.read(self.stop)
        self.assertIn('3 failed attempt(s)', logs.output[0])

    def test_transient_errors_are_logged_only_when_they_last(self):
        self.results.extend([OSError('connection reset'), http_error(502), http_error(429), OSError('timed out')])
        with self.assertNoLogs('terminus.modstream', 'ERROR'):
            self.assertEqual(self.stream.read(self.stop), modstream.RECONNECT_WAIT)
            self.clock.now += 60
            self.assertEqual(self.stream.read(self.stop), modstream.RECONNECT_WAIT * 2)
            self.clock.now += 60
            self.assertEqual(self.stream.read(self.stop), modstream.RATE_LIMIT_WAIT)
        self.clock.now += modstream.TRANSIENT_GRACE
        with self.assertLogs('terminus.modstream', 'ERROR') as logs:
            self.stream.read(self.stop)
        self.assertIn('OSError: timed out', logs.output[0])
        self.results.append(Response([]))
        with self.assertLogs('terminus.modstream', 'INFO') as logs:
            self.stream.read(self.stop)
        self.assertIn('again after 4 failed attempt(s)', logs.output[0])
        self.results.append(OSError('reset'))
        with self.assertNoLogs('terminus.modstream', 'ERROR'):
            self.assertEqual(self.stream.read(self.stop), modstream.RECONNECT_WAIT)

    def test_quiet_recovery_without_an_error(self):
        self.results.extend([OSError('reset'), Response([])])
        self.stream.read(self.stop)
        with self.assertLogs('terminus.modstream', 'INFO') as logs:
            self.stream.read(self.stop)
        self.assertNotIn('again', ' '.join(logs.output))

    def test_run_waits_while_switched_off(self):
        self.flag.value = False
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                self.flag.value = True
            if len(waits) == 3:
                self.stop.set()

        self.results.append(Response([signup('Later')]))
        ModStream(self.cfg, self.db, self.wake, opener=self.open, sleep=sleep, clock=self.clock).run(self.stop)
        self.assertEqual(waits, [modstream.OFF_POLL, modstream.OFF_POLL, modstream.RECONNECT_WAIT])
        self.assertEqual(self.pending(), ['Later'])


if __name__ == '__main__':
    unittest.main()
