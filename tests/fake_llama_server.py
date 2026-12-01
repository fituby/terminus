import argparse
import json
import math
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

parser = argparse.ArgumentParser()
parser.add_argument('--port', type=int, required=True)
parser.add_argument('--slot-save-path', required=True)
parser.add_argument('--parallel', type=int, default=1)
args, _ = parser.parse_known_args()

CALL_LOG = os.environ.get('FAKE_LLAMA_LOG')
SAVE_DIR = Path(args.slot_save_path)
IGNORE_ID_SLOT = bool(os.environ.get('FAKE_LLAMA_IGNORE_ID_SLOT'))
used_slots = set()


def record(**entry):
    if CALL_LOG:
        with open(CALL_LOG, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry) + '\n')


def token(text, p=1.0, alternative=None):
    top = [{'token': text, 'logprob': math.log(p)}]
    if alternative:
        top.append({'token': alternative[0], 'logprob': math.log(alternative[1])})
    return {'token': text, 'logprob': math.log(p), 'top_logprobs': top}


def completion(name):
    close = 'bad' in name.lower()
    word, other = (' true', ' false') if close else (' false', ' true')
    found = 'bad word' if close else 'nothing'
    content = json.dumps({'close': close, 'found': found})
    tokens = [token('{"'), token('close'), token('":'), token(word, 0.99, (other, 0.01)), token(', "'),
              token('found'), token('":'), token(f' "{found}"'), token('}')]
    return {'choices': [{'message': {'content': content}, 'logprobs': {'content': tokens}}]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == '/health':
            self.reply(200, {'status': 'ok'})
        elif self.path == '/props':
            self.reply(200, {'build_info': 'fake-1', 'total_slots': args.parallel})
        else:
            self.reply(404, {'error': 'not found'})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        url = urlparse(self.path)
        if url.path == '/v1/chat/completions':
            name = json.loads(body['messages'][1]['content'])['name']
            slot = args.parallel - 1 if IGNORE_ID_SLOT or body.get('id_slot') is None else body['id_slot']
            used_slots.add(slot)
            record(call='chat', name=name, slot=body.get('id_slot'), system=body['messages'][0]['content'])
            if name == 'crash':
                os._exit(3)
            self.reply(200, completion(name))
        elif url.path.startswith('/slots/'):
            slot = int(url.path.rsplit('/', 1)[1])
            action = parse_qs(url.query)['action'][0]
            path = SAVE_DIR / body['filename']
            record(call=action, slot=slot, filename=body['filename'])
            if action == 'save':
                path.write_bytes(b'fake kv cache')
                self.reply(200, {'id_slot': slot, 'filename': body['filename'],
                                 'n_saved': 3500 if slot in used_slots else 0})
            elif not path.is_file():
                self.reply(400, {'error': {'message': 'file not found'}})
            elif path.read_bytes() == b'broken':
                self.reply(400, {'error': {'message': 'n_stream mismatch'}})
            else:
                used_slots.add(slot)
                self.reply(200, {'id_slot': slot, 'filename': body['filename'], 'n_restored': 3500})
        else:
            self.reply(404, {'error': 'not found'})


if os.environ.get('FAKE_LLAMA_EXIT'):
    print('fake llama-server: failing on purpose', flush=True)
    sys.exit(int(os.environ['FAKE_LLAMA_EXIT']))
time.sleep(float(os.environ.get('FAKE_LLAMA_LOAD_SECONDS', '0')))
record(call='start', argv=sys.argv[1:])
print(f'fake llama-server listening on {args.port}', flush=True)
ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()
