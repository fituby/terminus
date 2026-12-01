import hashlib
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from terminus.db import Database
from terminus.modelfile import ModelFileError, download, ensure_model, verified_sha256
from tests.helpers import make_config

DATA = bytes(range(256)) * 4096
DATA_SHA = hashlib.sha256(DATA).hexdigest()


class FileServer:
    def __init__(self):
        self.ignore_range = False
        self.drop_after: list[int] = []
        self.status = 200
        self.requests: list[str | None] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                server.requests.append(self.headers.get('Range'))
                if server.status != 200:
                    self.send_error(server.status)
                    return
                start = 0
                range_header = self.headers.get('Range')
                if range_header and not server.ignore_range:
                    start = int(range_header.split('=')[1].rstrip('-'))
                    if start >= len(DATA):
                        self.send_response(416)
                        self.send_header('Content-Length', '0')
                        self.end_headers()
                        return
                    self.send_response(206)
                else:
                    self.send_response(200)
                body = DATA[start:]
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                if server.drop_after:
                    self.wfile.write(body[:server.drop_after.pop(0)])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.wfile.write(body)

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_port}/models/test-model.gguf'
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ModelFileTest(unittest.TestCase):
    def setUp(self):
        self.files = FileServer()
        base = make_config()
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp_dir.name) / 'data'
        self.models = self.data_dir / 'models'
        self.cfg = replace(base, data_dir=self.data_dir, model_url=self.files.url, model_sha256=DATA_SHA,
                           model_path=self.models / 'test-model.gguf')
        self.db = Database(':memory:')
        self.sleeps = []

    def tearDown(self):
        self.files.close()
        self.db.close()
        self.tmp_dir.cleanup()

    def ensure(self):
        return ensure_model(self.cfg, self.db, sleep=self.sleeps.append)

    def test_downloads_when_missing(self):
        path = self.ensure()
        self.assertEqual(path.read_bytes(), DATA)
        self.assertFalse(path.with_name(path.name + '.part').exists())
        self.assertEqual(self.files.requests, [None])

    def test_existing_matching_file_is_used_and_hash_cached(self):
        self.ensure()
        self.files.requests.clear()
        self.assertEqual(self.ensure(), self.cfg.model_path)
        self.assertEqual(self.files.requests, [])
        self.assertEqual(verified_sha256(self.cfg.model_path, self.db), DATA_SHA)

    def test_changed_file_is_replaced(self):
        self.models.mkdir(parents=True)
        self.cfg.model_path.write_bytes(b'old model')
        (self.models / 'other.gguf').write_bytes(b'other')
        (self.models / 'stale.gguf.part').write_bytes(b'stale')
        self.ensure()
        self.assertEqual(self.cfg.model_path.read_bytes(), DATA)
        self.assertEqual(sorted(p.name for p in self.models.iterdir()), ['test-model.gguf'])

    def test_resume_after_dropped_connection(self):
        self.files.drop_after = [100_000, 300_000]
        self.ensure()
        self.assertEqual(self.cfg.model_path.read_bytes(), DATA)
        self.assertEqual(self.files.requests, [None, 'bytes=100000-', 'bytes=400000-'])
        self.assertEqual(len(self.sleeps), 2)

    def test_resume_existing_part_file(self):
        self.models.mkdir(parents=True)
        (self.models / 'test-model.gguf.part').write_bytes(DATA[:5000])
        self.ensure()
        self.assertEqual(self.cfg.model_path.read_bytes(), DATA)
        self.assertEqual(self.files.requests, ['bytes=5000-'])

    def test_complete_part_file(self):
        self.models.mkdir(parents=True)
        (self.models / 'test-model.gguf.part').write_bytes(DATA)
        self.ensure()
        self.assertEqual(self.cfg.model_path.read_bytes(), DATA)

    def test_server_ignoring_range_restarts(self):
        self.models.mkdir(parents=True)
        (self.models / 'test-model.gguf.part').write_bytes(b'garbage-garbage')
        self.files.ignore_range = True
        self.ensure()
        self.assertEqual(self.cfg.model_path.read_bytes(), DATA)

    def test_hash_mismatch(self):
        self.cfg = replace(self.cfg, model_sha256='0' * 64)
        with self.assertRaises(ModelFileError) as ctx:
            self.ensure()
        self.assertIn('expected 0000', str(ctx.exception))
        self.assertEqual(list(self.models.iterdir()), [])

    def test_no_hash_accepts_download(self):
        self.cfg = replace(self.cfg, model_sha256='')
        self.assertEqual(self.ensure().read_bytes(), DATA)

    def test_not_found_is_fatal(self):
        self.files.status = 404
        with self.assertRaises(ModelFileError):
            self.ensure()
        self.assertEqual(self.sleeps, [])

    def test_no_url(self):
        self.cfg = replace(self.cfg, model_url='')
        with self.assertRaises(ModelFileError) as ctx:
            self.ensure()
        self.assertIn('is missing', str(ctx.exception))

    def test_never_overwrites_a_file_outside_models_dir(self):
        own = Path(self.tmp_dir.name) / 'my-model.gguf'
        own.write_bytes(b'my own model')
        self.cfg = replace(self.cfg, model_path=own)
        with self.assertRaises(ModelFileError) as ctx:
            self.ensure()
        self.assertIn("doesn't match", str(ctx.exception))
        self.assertEqual(own.read_bytes(), b'my own model')

    def test_own_file_without_hash_is_used(self):
        own = Path(self.tmp_dir.name) / 'my-model.gguf'
        own.write_bytes(b'my own model')
        self.cfg = replace(self.cfg, model_path=own, model_sha256='')
        self.assertEqual(self.ensure(), own)
        self.assertEqual(self.files.requests, [])

    def test_gives_up_after_many_failures(self):
        self.files.status = 503
        part = Path(self.tmp_dir.name) / 'x.part'
        with self.assertRaises(ModelFileError) as ctx:
            download(self.files.url, part, DATA_SHA, sleep=self.sleeps.append)
        self.assertIn('HTTP 503', str(ctx.exception))
        self.assertEqual(len(self.sleeps), 19)
        self.assertLessEqual(max(self.sleeps), 60)


if __name__ == '__main__':
    unittest.main()
