import base64
import json
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from terminus.config import Secret
from terminus.lichess import CLOSED, MISSING, OPEN, LichessClient, LichessError
from terminus.zulip import ZulipClient, ZulipError
from tests.helpers import make_config


class Server:
    def __init__(self):
        self.requests: list[dict] = []
        self.responses: list[tuple[int, dict, dict]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def handle_any(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = self.rfile.read(length).decode() if length else ''
                url = urlparse(self.path)
                server.requests.append({'method': self.command, 'path': url.path,
                                        'query': parse_qs(url.query), 'form': parse_qs(body),
                                        'auth': self.headers.get('Authorization'),
                                        'agent': self.headers.get('User-Agent')})
                status, data, headers = server.responses.pop(0) if server.responses else (200, {}, {})
                raw = json.dumps(data).encode()
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PATCH = do_DELETE = handle_any

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_port}'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ZulipClientTest(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.sleeps = []
        cfg = replace(make_config(), zulip_url=self.server.url)
        self.client = ZulipClient(cfg, sleep=self.sleeps.append)

    def tearDown(self):
        self.server.close()

    def test_auth_and_me(self):
        self.server.responses = [(200, {'result': 'success', 'user_id': 101, 'full_name': 'Terminus',
                                        'email': 'terminus-bot@zulip.example.org'}, {})]
        me = self.client.me()
        self.assertEqual((me.user_id, me.full_name), (101, 'Terminus'))
        request = self.server.requests[0]
        self.assertEqual((request['method'], request['path']), ('GET', '/api/v1/users/me'))
        expected = base64.b64encode(b'terminus-bot@zulip.example.org:key').decode()
        self.assertEqual(request['auth'], 'Basic ' + expected)
        self.assertEqual(request['agent'], 'terminus-bot')

    def test_register_sends_json_params(self):
        self.server.responses = [(200, {'queue_id': 'q1', 'last_event_id': -1, 'max_message_id': 99}, {})]
        queue = self.client.register()
        self.assertEqual((queue.queue_id, queue.max_message_id), ('q1', 99))
        form = self.server.requests[0]['form']
        self.assertEqual(form['event_types'], ['["message"]'])
        self.assertEqual(form['apply_markdown'], ['false'])

    def test_send_react_move(self):
        self.server.responses = [(200, {'id': 1234}, {}), (200, {}, {}), (200, {}, {})]
        self.assertEqual(self.client.send('usernames-stream', '/Name', 'Found: "x" — score: 1%'), 1234)
        self.client.add_reaction(55, 'ban')
        self.client.move(55, 'Terminus: closed accounts')
        send, react, move = self.server.requests
        self.assertEqual(send['form'], {'type': ['stream'], 'to': ['usernames-stream'], 'topic': ['/Name'],
                                        'content': ['Found: "x" — score: 1%']})
        self.assertEqual((react['path'], react['form']['emoji_name']), ('/api/v1/messages/55/reactions', ['ban']))
        self.assertEqual((move['method'], move['path']), ('PATCH', '/api/v1/messages/55'))
        self.assertEqual(move['form'], {'topic': ['Terminus: closed accounts'], 'propagate_mode': ['change_one'],
                                        'send_notification_to_old_thread': ['false'],
                                        'send_notification_to_new_thread': ['false']})

    def test_remove_reaction(self):
        self.server.responses = [(200, {}, {}),
                                 (400, {'result': 'error', 'code': 'BAD_REQUEST', 'msg': 'Invalid message(s)'}, {})]
        self.client.remove_reaction(55, 'working_on_it')
        self.client.remove_reaction(56, 'working_on_it')
        request = self.server.requests[0]
        self.assertEqual((request['method'], request['path'], request['form']),
                         ('DELETE', '/api/v1/messages/55/reactions', {'emoji_name': ['working_on_it']}))

    def test_existing_reaction_is_fine(self):
        self.server.responses = [(400, {'result': 'error', 'code': 'BAD_REQUEST', 'msg': 'Reaction already exists.'},
                                  {})]
        self.client.add_reaction(55, 'ban')

    def test_message_lookup(self):
        self.server.responses = [
            (200, {'message': {'id': 5, 'type': 'stream', 'display_recipient': 'mod-notify', 'subject': 'Watcher: Ru',
                               'sender_id': 9, 'sender_email': 'w@x', 'content': 'raw', 'timestamp': 1}}, {}),
            (400, {'result': 'error', 'code': 'BAD_REQUEST', 'msg': 'Invalid message(s)'}, {})]
        found = self.client.message(5)
        self.assertEqual((found.stream, found.topic, found.content), ('mod-notify', 'Watcher: Ru', 'raw'))
        self.assertEqual(self.server.requests[0]['query']['apply_markdown'], ['false'])
        self.assertIsNone(self.client.message(6))

    def test_messages_after_skips_private(self):
        self.server.responses = [(200, {'messages': [
            {'id': 7, 'type': 'private', 'display_recipient': [], 'subject': '', 'sender_id': 1, 'sender_email': 'a',
             'content': 'dm', 'timestamp': 1},
            {'id': 8, 'type': 'stream', 'display_recipient': 's', 'subject': 't', 'sender_id': 1, 'sender_email': 'a',
             'content': 'hi', 'timestamp': 1}]}, {})]
        self.assertEqual([m.id for m in self.client.messages_after(6)], [8])
        query = self.server.requests[0]['query']
        self.assertEqual((query['anchor'], query['include_anchor'], query['num_before']), (['6'], ['false'], ['0']))

    def test_rate_limit_is_retried(self):
        self.server.responses = [(429, {'result': 'error', 'code': 'RATE_LIMIT_HIT', 'retry-after': 2.5}, {}),
                                 (200, {'id': 1}, {})]
        self.assertEqual(self.client.send('s', 't', 'c'), 1)
        self.assertEqual(self.sleeps, [2.5])

    def test_error_code_and_detail(self):
        self.server.responses = [(400, {'result': 'error', 'code': 'BAD_EVENT_QUEUE_ID', 'msg': 'Bad event queue id'},
                                  {})]
        with self.assertRaises(ZulipError) as ctx:
            self.client.events('q1', 3)
        self.assertEqual((ctx.exception.code, ctx.exception.status, ctx.exception.detail),
                         ('BAD_EVENT_QUEUE_ID', 400, 'Bad event queue id'))

    def test_key_from_file_is_reread(self):
        self.client.api_key = Secret('ZULIP_API_KEY', value='other')
        self.server.responses = [(200, {'id': 1}, {})]
        self.client.send('s', 't', 'c')
        self.assertEqual(self.server.requests[0]['auth'],
                         'Basic ' + base64.b64encode(b'terminus-bot@zulip.example.org:other').decode())


class LichessClientTest(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        self.sleeps = []
        self.cfg = replace(make_config(), lichess_url=self.server.url)

    def tearDown(self):
        self.server.close()

    def client(self, token=True):
        cfg = self.cfg if token else replace(self.cfg, lichess_token=None)
        return LichessClient(cfg, sleep=self.sleeps.append)

    def test_account_states(self):
        self.server.responses = [(200, {'id': 'goodname', 'username': 'GoodName'}, {}),
                                 (200, {'id': 'gone', 'username': 'Gone', 'disabled': True}, {}),
                                 (404, {'error': 'Not found'}, {})]
        client = self.client()
        account = client.account('goodname')
        self.assertEqual((account.status, account.username), (OPEN, 'GoodName'))
        self.assertEqual(client.account('gone').status, CLOSED)
        self.assertEqual(client.account('nobody').status, MISSING)
        self.assertEqual(self.server.requests[0]['path'], '/api/user/goodname')
        self.assertEqual(self.server.requests[0]['auth'], 'Bearer lip_token')

    def test_no_token_means_no_auth_header(self):
        self.server.responses = [(200, {'id': 'goodname', 'username': 'GoodName'}, {})]
        client = self.client(token=False)
        self.assertFalse(client.can_close)
        self.assertEqual(client.account('goodname').username, 'GoodName')
        self.assertIsNone(self.server.requests[0]['auth'])
        with self.assertRaises(LichessError):
            client.close('goodname')
        self.assertEqual(len(self.server.requests), 1)

    def test_close(self):
        self.server.responses = [(200, {'ok': True}, {})]
        self.client().close('badname')
        request = self.server.requests[0]
        self.assertEqual((request['method'], request['path'], request['auth']),
                         ('POST', '/mod/badname/close', 'Bearer lip_token'))

    def test_mod_note(self):
        self.server.responses = [(200, {'ok': True}, {})]
        self.client().add_mod_note('badname', 'Closed for username')
        request = self.server.requests[0]
        self.assertEqual((request['method'], request['path'], request['auth']),
                         ('POST', '/api/user/badname/note', 'Bearer lip_token'))
        self.assertEqual(request['form'], {'text': ['Closed for username'], 'mod': ['true'], 'dox': ['false']})

    def test_token_scopes(self):
        self.server.responses = [
            (200, {'lip_token': {'userId': 'terminus', 'scopes': 'web:mod,note:write', 'expires': None}}, {}),
            (200, {'lip_token': {'userId': 'terminus', 'scopes': 'web:mod', 'expires': None}}, {}),
            (200, {'lip_token': None}, {})]
        client = self.client()
        self.assertEqual(client.missing_scopes(), [])
        self.assertEqual(client.missing_scopes(), ['note:write'])
        self.assertIsNone(client.missing_scopes())
        request = self.server.requests[0]
        self.assertEqual((request['method'], request['path'], request['auth']), ('POST', '/api/token/test', None))
        self.assertIsNone(self.client(token=False).token_scopes())

    def test_rate_limit_waits_a_minute(self):
        self.server.responses = [(429, {}, {}), (200, {'id': 'goodname', 'username': 'GoodName'}, {})]
        self.assertEqual(self.client().account('goodname').status, OPEN)
        self.assertEqual(self.sleeps, [60])

    def test_server_error(self):
        self.server.responses = [(500, {'error': 'boom'}, {})]
        with self.assertRaises(LichessError):
            self.client().account('goodname')


if __name__ == '__main__':
    unittest.main()
