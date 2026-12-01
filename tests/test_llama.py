import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from terminus.config import Secret
from terminus.llama import Evaluator, LlamaError, LlamaServer
from terminus.model import ModelError
from tests.helpers import make_config

FAKE = Path(__file__).parent / 'fake_llama_server.py'
PROMPT = 'Answer {"close": true, "found": "..."}'


class LlamaTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self.call_log = self.tmp / 'calls.jsonl'
        os.environ['FAKE_LLAMA_LOG'] = str(self.call_log)
        self.model = self.tmp / 'model.gguf'
        self.model.write_bytes(b'gguf')
        self.cache_dir = self.tmp / 'slot-cache'
        self.prompt_file = self.tmp / 'prompt.md'
        self.prompt_file.write_text(PROMPT, encoding='utf-8')
        self.cfg = replace(make_config(), system_prompt=Secret('SYSTEM_PROMPT', path=self.prompt_file))
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.stop()
        os.environ.pop('FAKE_LLAMA_LOG', None)
        os.environ.pop('FAKE_LLAMA_EXIT', None)
        os.environ.pop('FAKE_LLAMA_IGNORE_ID_SLOT', None)
        self.tmp_dir.cleanup()

    def server(self, slots=1, threads=None, extra=()):
        server = LlamaServer([sys.executable, str(FAKE)], self.model, slots, 4096, threads, extra, self.cache_dir)
        self.servers.append(server)
        return server

    def calls(self, kind=None):
        if not self.call_log.exists():
            return []
        entries = [json.loads(line) for line in self.call_log.read_text(encoding='utf-8').splitlines()]
        return [e for e in entries if kind is None or e['call'] == kind]

    def clear_calls(self):
        self.call_log.unlink(missing_ok=True)


class LlamaServerTest(LlamaTestBase):
    def test_args(self):
        server = self.server(slots=4, threads=6, extra=('-ngl', '99'))
        server.port = 1234
        args = server.args()
        self.assertEqual(args[:2], [sys.executable, str(FAKE)])
        for expected in (['-m', str(self.model)], ['--alias', 'terminus'], ['--host', '127.0.0.1'],
                         ['--port', '1234'], ['--parallel', '4'], ['-c', '16384'], ['--cache-ram', '0'],
                         ['--slot-save-path', str(self.cache_dir)], ['-t', '6'], ['-ngl', '99']):
            index = args.index(expected[0])
            self.assertEqual(args[index:index + len(expected)], expected)
        self.assertIn('--kv-unified', args)
        self.assertIn('--jinja', args)
        self.assertIn('--kv-unified', self.server(slots=1).args())
        self.assertNotIn('-t', self.server(slots=1).args())

    def test_first_start_fills_and_saves_cache(self):
        server = self.server()
        server.start()
        self.assertEqual(server.build_info, 'fake-1')
        server.prepare(PROMPT)
        chats = self.calls('chat')
        self.assertEqual([(c['name'], c['slot']) for c in chats], [('warmup', 0)])
        self.assertEqual([(c['slot'], c['filename']) for c in self.calls('save')],
                         [(0, server.cache_name(PROMPT))])
        self.assertTrue((self.cache_dir / server.cache_name(PROMPT)).is_file())

    def test_restart_restores_without_warmup(self):
        first = self.server()
        first.start()
        first.prepare(PROMPT)
        first.stop()
        self.clear_calls()
        second = self.server()
        second.start()
        second.prepare(PROMPT)
        self.assertEqual(self.calls('chat'), [])
        self.assertEqual([c['slot'] for c in self.calls('restore')], [0])

    def test_several_slots_get_the_saved_cache(self):
        server = self.server(slots=3)
        server.start()
        server.prepare(PROMPT)
        self.assertEqual(len(self.calls('chat')), 1)
        self.assertEqual([c['slot'] for c in self.calls('save')], [0])
        self.assertEqual([c['slot'] for c in self.calls('restore')], [1, 2])

    def test_warmup_in_another_slot_is_found(self):
        os.environ['FAKE_LLAMA_IGNORE_ID_SLOT'] = '1'
        server = self.server(slots=3)
        server.start()
        server.prepare(PROMPT)
        self.assertEqual([c['slot'] for c in self.calls('save')], [0, 1, 2])
        self.assertEqual([c['slot'] for c in self.calls('restore')], [0, 1])

    def test_broken_cache_file_is_rebuilt(self):
        server = self.server()
        server.start()
        self.cache_dir.mkdir(exist_ok=True)
        (self.cache_dir / server.cache_name(PROMPT)).write_bytes(b'broken')
        server.prepare(PROMPT)
        self.assertEqual(len(self.calls('chat')), 1)
        self.assertEqual((self.cache_dir / server.cache_name(PROMPT)).read_bytes(), b'fake kv cache')

    def test_old_cache_files_are_deleted(self):
        server = self.server()
        server.start()
        self.cache_dir.mkdir(exist_ok=True)
        (self.cache_dir / 'old.bin').write_bytes(b'x')
        server.prepare(PROMPT)
        self.assertEqual([p.name for p in self.cache_dir.iterdir()], [server.cache_name(PROMPT)])

    def test_cache_name_depends_on_model_prompt_and_build(self):
        server = self.server()
        name = server.cache_name(PROMPT)
        self.assertRegex(name, r'^model\.prompt-[0-9a-f]{8}\.[0-9a-f]{16}\.bin$')
        self.assertNotEqual(name, server.cache_name(PROMPT + ' changed'))
        server.build_info = 'other'
        self.assertNotEqual(name, server.cache_name(PROMPT))
        changed_model = server.cache_name(PROMPT)
        server.model_sha256 = 'a' * 64
        with_sha = server.cache_name(PROMPT)
        self.assertNotEqual(changed_model, with_sha)
        server.model_sha256 = 'b' * 64
        self.assertNotEqual(with_sha, server.cache_name(PROMPT))

    def test_cache_name_is_the_same_for_any_slot_count(self):
        self.assertEqual(self.server(slots=1).cache_name(PROMPT), self.server(slots=4).cache_name(PROMPT))

    def test_start_failure_shows_output(self):
        os.environ['FAKE_LLAMA_EXIT'] = '7'
        server = self.server()
        with self.assertRaises(LlamaError) as ctx:
            server.start()
        self.assertIn('exited with code 7', str(ctx.exception))
        self.assertIn('failing on purpose', str(ctx.exception))
        self.assertIsInstance(ctx.exception, ModelError)


class EvaluatorTest(LlamaTestBase):
    def evaluator(self):
        server = self.server()
        server.start()
        return Evaluator(self.cfg, server)

    def test_evaluate(self):
        evaluator = self.evaluator()
        answer, sha = evaluator.evaluate('BadName')
        self.assertTrue(answer.close)
        self.assertEqual(answer.found, 'bad word')
        self.assertAlmostEqual(answer.score, 0.99)
        good, _ = evaluator.evaluate('GoodName')
        self.assertFalse(good.close)
        self.assertAlmostEqual(good.score, 0.01)
        self.assertEqual(len(sha), 64)
        self.assertEqual([c['name'] for c in self.calls('chat')], ['warmup', 'BadName', 'GoodName'])
        self.assertEqual(evaluator.model_name, 'model.gguf')

    def test_prompt_change_builds_new_cache(self):
        evaluator = self.evaluator()
        _, first_sha = evaluator.evaluate('BadName')
        old_name = evaluator.server.cache_name(PROMPT)
        self.prompt_file.write_text(PROMPT + ' v2', encoding='utf-8')
        os.utime(self.prompt_file, ns=(0, self.prompt_file.stat().st_mtime_ns + 1_000_000_000))
        _, second_sha = evaluator.evaluate('BadName')
        self.assertNotEqual(first_sha, second_sha)
        self.assertEqual([c['name'] for c in self.calls('chat')], ['warmup', 'BadName', 'warmup', 'BadName'])
        self.assertTrue(self.calls('chat')[-1]['system'].endswith(' v2'))
        self.assertEqual([p.name for p in self.cache_dir.iterdir()],
                         [evaluator.server.cache_name(PROMPT + ' v2')])
        self.assertNotEqual(old_name, evaluator.server.cache_name(PROMPT + ' v2'))

    def test_crash_restarts_server(self):
        evaluator = self.evaluator()
        evaluator.evaluate('BadName')
        with self.assertRaises(ModelError):
            evaluator.evaluate('crash')
        answer, _ = evaluator.evaluate('BadName')
        self.assertTrue(answer.close)
        self.assertGreaterEqual(len(self.calls('start')), 3)
        self.assertEqual(len([c for c in self.calls('chat') if c['name'] == 'warmup']), 1)


if __name__ == '__main__':
    unittest.main()
