import os
import tempfile
import unittest
from pathlib import Path

from terminus.config import ConfigError, LiveFlag, Secret, load_config, merged_environment, read_env_file
from tests.helpers import base_env

MODEL_URL = 'https://models.example.org/files/example-model.gguf'
SHA = '0123456789abcdef' * 4


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self.env = base_env(self.tmp)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_defaults(self):
        cfg = load_config(self.env)
        self.assertEqual(cfg.zulip_url, 'https://zulip.example.org')
        self.assertEqual(cfg.lichess_url, 'https://lichess.org')
        self.assertEqual(cfg.close_threshold, 0.98)
        self.assertIsNone(cfg.suggest_close_threshold)
        self.env['SUGGEST_CLOSE_THRESHOLD'] = '0.9'
        self.assertEqual(load_config(self.env).suggest_close_threshold, 0.9)
        self.assertTrue(cfg.dry_run.get())
        self.assertEqual(cfg.llama_slots, 1)
        self.assertEqual(cfg.llama_ctx_per_slot, 4096)
        self.assertIsNone(cfg.llama_threads)
        self.assertEqual(cfg.llama_extra_args, ())
        self.assertEqual(cfg.db_path, self.tmp / 'data' / 'terminus.sqlite3')
        self.assertEqual(cfg.log_level, 'INFO')

    def test_missing_required_are_all_listed(self):
        del self.env['ZULIP_API_KEY']
        self.env['LICHESS_TOKEN'] = '  '
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env)
        self.assertIn('ZULIP_API_KEY or ZULIP_API_KEY_FILE is required', str(ctx.exception))

    def test_dry_run_values(self):
        for raw, expected in [('0', False), ('false', False), ('No', False), ('1', True), ('TRUE', True)]:
            self.env['DRY_RUN'] = raw
            self.assertEqual(load_config(self.env).dry_run.get(), expected, raw)
        self.env['DRY_RUN'] = 'maybe'
        self.assertRaises(ConfigError, load_config, self.env)

    def test_numbers_are_validated(self):
        for name, raw in [('CLOSE_THRESHOLD', '1.5'), ('CLOSE_THRESHOLD', 'high'), ('SUGGEST_CLOSE_THRESHOLD', '-1'),
                          ('SUGGEST_CLOSE_THRESHOLD', 'low'), ('LLAMA_SLOTS', '0'),
                          ('LLAMA_THREADS', '-2'), ('LLAMA_CTX_PER_SLOT', '100')]:
            env = dict(self.env, **{name: raw})
            with self.assertRaises(ConfigError, msg=f'{name}={raw}') as ctx:
                load_config(env)
            self.assertIn(name, str(ctx.exception))

    def test_llama_options(self):
        self.env.update(LLAMA_SLOTS='4', LLAMA_THREADS='6', LLAMA_EXTRA_ARGS='-ngl 99 --flash-attn "on"')
        cfg = load_config(self.env)
        self.assertEqual((cfg.llama_slots, cfg.llama_threads), (4, 6))
        self.assertEqual(cfg.llama_extra_args, ('-ngl', '99', '--flash-attn', 'on'))

    def test_no_model_defaults(self):
        cfg = load_config(self.env)
        self.assertEqual((cfg.model_url, cfg.model_sha256), ('', ''))
        del self.env['MODEL_PATH']
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env)
        self.assertIn('MODEL_URL or MODEL_PATH is required', str(ctx.exception))

    def test_model_download_goes_to_data_dir(self):
        del self.env['MODEL_PATH']
        self.env.update(MODEL_URL=MODEL_URL, MODEL_SHA256=SHA)
        cfg = load_config(self.env)
        self.assertEqual(cfg.model_url, MODEL_URL)
        self.assertEqual(cfg.model_sha256, SHA)
        self.assertEqual(cfg.model_path, self.tmp / 'data' / 'models' / 'example-model.gguf')

    def test_model_url_needs_sha256(self):
        del self.env['MODEL_PATH']
        self.env['MODEL_URL'] = MODEL_URL
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env)
        self.assertIn('MODEL_SHA256 is required when MODEL_URL is set', str(ctx.exception))

    def test_model_url_without_gguf_name(self):
        del self.env['MODEL_PATH']
        self.env.update(MODEL_URL='https://example.org/download?id=1', MODEL_SHA256=SHA)
        self.assertRaises(ConfigError, load_config, self.env)
        self.env['MODEL_PATH'] = str(self.tmp / 'model.gguf')
        self.assertEqual(load_config(self.env).model_url, 'https://example.org/download?id=1')

    def test_model_path_must_exist_without_url(self):
        self.env['MODEL_PATH'] = str(self.tmp / 'missing.gguf')
        self.assertRaises(ConfigError, load_config, self.env)
        self.env['LLAMA_SERVER_URL'] = 'http://127.0.0.1:8080/'
        self.assertEqual(load_config(self.env).llama_server_url, 'http://127.0.0.1:8080')
        del self.env['MODEL_PATH']
        self.assertIsNone(load_config(self.env).model_path)

    def test_missing_model_file_is_fine_with_url(self):
        self.env.update(MODEL_PATH=str(self.tmp / 'later.gguf'), MODEL_URL=MODEL_URL, MODEL_SHA256=SHA)
        self.assertEqual(load_config(self.env).model_path, self.tmp / 'later.gguf')

    def test_model_sha256(self):
        self.env['MODEL_SHA256'] = SHA.upper()
        self.assertEqual(load_config(self.env).model_sha256, SHA)
        self.env['MODEL_SHA256'] = 'abc'
        self.assertRaises(ConfigError, load_config, self.env)

    def test_log_level(self):
        self.env['LOG_LEVEL'] = 'debug'
        self.assertEqual(load_config(self.env).log_level, 'DEBUG')
        self.env['LOG_LEVEL'] = 'loud'
        self.assertRaises(ConfigError, load_config, self.env)

    def test_log_format(self):
        self.assertEqual(load_config(self.env).log_format, 'json')
        self.env['LOG_FORMAT'] = 'Text'
        self.assertEqual(load_config(self.env).log_format, 'text')
        self.env['LOG_FORMAT'] = 'xml'
        self.assertRaises(ConfigError, load_config, self.env)


class SecretTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self.env = base_env(self.tmp)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_value_or_file(self):
        key_file = self.tmp / 'zulip_key'
        key_file.write_text('from-file\n', encoding='utf-8')
        del self.env['ZULIP_API_KEY']
        self.env['ZULIP_API_KEY_FILE'] = str(key_file)
        self.env['SYSTEM_PROMPT_FILE'] = ''
        self.env['SYSTEM_PROMPT'] = 'line 1\nline 2\n'
        cfg = load_config(self.env)
        self.assertEqual(cfg.zulip_api_key.get(), 'from-file')
        self.assertEqual(cfg.system_prompt.get(), 'line 1\nline 2')
        self.assertEqual(cfg.lichess_token.get(), 'lip_token')

    def test_errors(self):
        self.env['ZULIP_API_KEY_FILE'] = str(self.tmp / 'zulip_key')
        del self.env['LICHESS_TOKEN']
        empty = self.tmp / 'empty'
        empty.write_text('  \n', encoding='utf-8')
        self.env['SYSTEM_PROMPT_FILE'] = str(empty)
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env)
        message = str(ctx.exception)
        self.assertIn('set either ZULIP_API_KEY or ZULIP_API_KEY_FILE', message)
        self.assertIn('SYSTEM_PROMPT_FILE', message)
        self.assertIn('is empty', message)

    def test_missing_file(self):
        del self.env['LICHESS_TOKEN']
        self.env['LICHESS_TOKEN_FILE'] = str(self.tmp / 'nope')
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env)
        self.assertIn('LICHESS_TOKEN_FILE', str(ctx.exception))

    def test_file_change_is_picked_up(self):
        path = self.tmp / 'token'
        path.write_text('old', encoding='utf-8')
        secret = Secret('LICHESS_TOKEN', path=path)
        self.assertEqual(secret.get(), 'old')
        path.write_text('newer', encoding='utf-8')
        os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 1_000_000_000))
        self.assertEqual(secret.get(), 'newer')

    def test_last_good_value_is_kept(self):
        path = self.tmp / 'token'
        path.write_text('good', encoding='utf-8')
        secret = Secret('LICHESS_TOKEN', path=path)
        self.assertEqual(secret.get(), 'good')
        path.unlink()
        self.assertEqual(secret.get(), 'good')
        path.write_text('', encoding='utf-8')
        self.assertEqual(secret.get(), 'good')

    def test_repr_hides_value(self):
        cfg = load_config(self.env)
        self.assertNotIn('lip_token', repr(cfg))
        self.assertNotIn("'key'", repr(cfg))


class DryRunTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self.env = base_env(self.tmp)
        self.flag_file = self.tmp / 'dry_run'

    def tearDown(self):
        self.tmp_dir.cleanup()

    def write(self, text):
        self.flag_file.write_text(text, encoding='utf-8')
        self.tick = getattr(self, 'tick', 0) + 1
        os.utime(self.flag_file, (1_700_000_000 + self.tick, 1_700_000_000 + self.tick))

    def test_token_optional_in_dry_run(self):
        del self.env['LICHESS_TOKEN']
        cfg = load_config(self.env)
        self.assertIsNone(cfg.lichess_token)
        self.env['DRY_RUN'] = '0'
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env)
        self.assertIn('required when DRY_RUN=0', str(ctx.exception))

    def test_file_switches_live(self):
        self.write('1\n')
        self.env['DRY_RUN_FILE'] = str(self.flag_file)
        flag = load_config(self.env).dry_run
        self.assertTrue(flag.get())
        self.write('0\n')
        self.assertFalse(flag.get())
        self.write('1')
        self.assertTrue(flag.get())

    def test_file_fails_safe(self):
        flag = LiveFlag('DRY_RUN', path=self.flag_file)
        self.assertTrue(flag.get())
        self.write('0')
        self.assertFalse(flag.get())
        self.write('maybe')
        self.assertTrue(flag.get())
        self.write('0')
        self.assertFalse(flag.get())
        self.flag_file.unlink()
        self.assertTrue(flag.get())
        self.write('')
        self.assertTrue(flag.get())

    def test_file_without_token_is_allowed(self):
        del self.env['LICHESS_TOKEN']
        self.write('0')
        self.env['DRY_RUN_FILE'] = str(self.flag_file)
        self.assertFalse(load_config(self.env).dry_run.get())

    def test_not_both(self):
        self.env.update(DRY_RUN='1', DRY_RUN_FILE=str(self.flag_file))
        self.assertRaises(ConfigError, load_config, self.env)



class SuspSignupsTest(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmp_dir.name)
        self.env = base_env(self.tmp)
        self.flag_file = self.tmp / 'susp_signups'

    def tearDown(self):
        self.tmp_dir.cleanup()

    def write(self, text):
        self.flag_file.write_text(text, encoding='utf-8')
        self.tick = getattr(self, 'tick', 0) + 1
        os.utime(self.flag_file, (1_700_000_000 + self.tick, 1_700_000_000 + self.tick))

    def errors(self):
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.env)
        return str(ctx.exception)

    def test_not_configured_by_default(self):
        cfg = load_config(self.env)
        self.assertIsNone(cfg.susp_signups)
        self.assertEqual(cfg.susp_signups_max_queue, 200)
        self.env['SUSP_SIGNUPS'] = '0'
        self.assertIsNone(load_config(self.env).susp_signups)

    def test_switched_on_needs_topic_and_token(self):
        self.env['SUSP_SIGNUPS'] = '1'
        self.assertIn('SUSP_SIGNUPS_TOPIC is required', self.errors())
        self.env['SUSP_SIGNUPS_TOPIC'] = 'Suspicious signups'
        cfg = load_config(self.env)
        self.assertTrue(cfg.susp_signups.get())
        self.assertEqual(cfg.susp_signups_topic, 'Suspicious signups')
        del self.env['LICHESS_TOKEN']
        self.assertIn('LICHESS_TOKEN or LICHESS_TOKEN_FILE is required with SUSP_SIGNUPS', self.errors())

    def test_file_switches_live_and_is_off_when_missing_or_invalid(self):
        self.env.update(SUSP_SIGNUPS_FILE=str(self.flag_file), SUSP_SIGNUPS_TOPIC='Suspicious signups')
        flag = load_config(self.env).susp_signups
        self.assertFalse(flag.get())
        self.write('1\n')
        self.assertTrue(flag.get())
        self.write('maybe')
        self.assertFalse(flag.get())
        self.write('1')
        self.assertTrue(flag.get())
        self.write('0')
        self.assertFalse(flag.get())
        self.write('1')
        self.flag_file.unlink()
        self.assertFalse(flag.get())

    def test_invalid_values(self):
        self.env.update(SUSP_SIGNUPS='maybe', SUSP_SIGNUPS_TOPIC='Suspicious signups')
        self.assertIn('SUSP_SIGNUPS must be 1 or 0', self.errors())
        self.env.update(SUSP_SIGNUPS='1', SUSP_SIGNUPS_FILE=str(self.flag_file))
        self.assertIn('not both', self.errors())
        del self.env['SUSP_SIGNUPS']
        self.env['SUSP_SIGNUPS_MAX_QUEUE'] = '0'
        self.assertIn('SUSP_SIGNUPS_MAX_QUEUE must be at least 1', self.errors())
        self.env['SUSP_SIGNUPS_MAX_QUEUE'] = '50'
        self.assertEqual(load_config(self.env).susp_signups_max_queue, 50)


class EnvFileTest(unittest.TestCase):
    def test_docker_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.env'
            path.write_text('﻿# comment\n\nA=1\n  B = two words \nC="quoted"\nD=x=y\nPASSTHROUGH\n',
                            encoding='utf-8')
            values = read_env_file(path)
        self.assertEqual(values, {'A': '1', 'B': ' two words ', 'C': '"quoted"', 'D': 'x=y'})

    def test_environment_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'test.env'
            path.write_text('A=file\nB=file\n', encoding='utf-8')
            merged = merged_environment({'A': 'env'}, path)
        self.assertEqual(merged['A'], 'env')
        self.assertEqual(merged['B'], 'file')
        self.assertEqual(merged_environment({'A': 'env'}, None), {'A': 'env'})


if __name__ == '__main__':
    unittest.main()
