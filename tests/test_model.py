import json
import math
import unittest
from pathlib import Path

from terminus.model import (ModelError, answer_schema, build_request, interpret_response, parse_reply,
                            score_from_logprobs, should_close, should_suggest_close)

FIXTURES = Path(__file__).parent / 'fixtures'


def token(text, logprob=0.0, alternatives=()):
    top = [{'token': text, 'logprob': logprob}] + [{'token': t, 'logprob': lp} for t, lp in alternatives]
    return {'token': text, 'logprob': logprob, 'top_logprobs': top}


def response(content, logprobs):
    return {'choices': [{'message': {'content': content}, 'logprobs': {'content': logprobs}}]}


CLOSE_FIRST_TOKENS = [
    token('{"'), token('close'), token('":'),
    token(' true', math.log(0.9), [(' false', math.log(0.1))]),
    token(', "'), token('found'), token('":'), token(' "'), token('bad'), token('"}'),
]


class SchemaTest(unittest.TestCase):
    def test_close_first(self):
        schema = answer_schema('Reply {"close": true, "found": "..."}')
        self.assertEqual(list(schema['properties']), ['close', 'found'])
        self.assertEqual(schema['required'], ['close', 'found'])

    def test_found_first(self):
        schema = answer_schema('Reply {"found": "...", "close": true}')
        self.assertEqual(list(schema['properties']), ['found', 'close'])

    def test_request(self):
        system = 'Reply {"close": true, "found": "..."}'
        payload = build_request(system, 'BadName')
        self.assertEqual(payload['messages'][0], {'role': 'system', 'content': system})
        self.assertEqual(json.loads(payload['messages'][1]['content']), {'name': 'BadName', 'location': 'unknown'})
        self.assertEqual(payload['temperature'], 0)
        self.assertEqual(payload['max_tokens'], 100)
        self.assertEqual(payload['chat_template_kwargs'], {'enable_thinking': False})
        self.assertTrue(payload['logprobs'])
        self.assertEqual(payload['top_logprobs'], 10)
        self.assertEqual(payload['response_format']['json_schema']['schema'], answer_schema(system))


class ReplyTest(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(parse_reply('{"close": true, "found": "bad word"}'), {'close': True, 'found': 'bad word'})

    def test_string_bool_and_missing_found(self):
        self.assertEqual(parse_reply('{"close": "False"}'), {'close': False, 'found': ''})

    def test_last_object_wins_and_thinking_ignored(self):
        text = '<think>{"close": true}</think> draft {"close": true, "found": "a"} final {"close": false, "found": "b"}'
        self.assertEqual(parse_reply(text), {'close': False, 'found': 'b'})

    def test_unparseable(self):
        self.assertIsNone(parse_reply('no json here'))
        self.assertIsNone(parse_reply('{"found": "x"}'))
        self.assertIsNone(parse_reply(''))


class ScoreTest(unittest.TestCase):
    def test_close_first_score(self):
        self.assertAlmostEqual(score_from_logprobs(CLOSE_FIRST_TOKENS), 0.9)

    def test_partial_tokens(self):
        tokens = [token('{"close":'), token(' t', math.log(0.3), [(' f', math.log(0.6)), (' x', math.log(0.1))])]
        self.assertAlmostEqual(score_from_logprobs(tokens), 1 / 3)

    def test_no_alternatives_listed(self):
        tokens = [token('{"close":'), {'token': ' false', 'logprob': -0.01, 'top_logprobs': []}]
        self.assertEqual(score_from_logprobs(tokens), 0.0)

    def test_missing(self):
        self.assertIsNone(score_from_logprobs(None))
        self.assertIsNone(score_from_logprobs([token('{"found": "x"}')]))

    def test_real_llama_response_matches_eval(self):
        r = json.loads((FIXTURES / 'llama_response.json').read_text(encoding='utf-8'))
        answer = interpret_response(r, seconds=1.5)
        self.assertFalse(answer.close)
        self.assertEqual(answer.found, 'an ordinary word')
        self.assertAlmostEqual(answer.score, 0.00013032460487834763, places=15)
        self.assertEqual(answer.seconds, 1.5)


class InterpretTest(unittest.TestCase):
    def test_ok(self):
        answer = interpret_response(response('{"close": true, "found": "bad"}', CLOSE_FIRST_TOKENS), 2.0)
        self.assertTrue(answer.close)
        self.assertEqual(answer.found, 'bad')
        self.assertAlmostEqual(answer.score, 0.9)

    def test_errors(self):
        self.assertRaises(ModelError, interpret_response, {'error': 'x'}, 0)
        self.assertRaises(ModelError, interpret_response, response('nonsense', CLOSE_FIRST_TOKENS), 0)
        self.assertRaises(ModelError, interpret_response,
                          {'choices': [{'message': {'content': '{"close": true, "found": ""}'}}]}, 0)


class ShouldCloseTest(unittest.TestCase):
    def test_needs_close_and_threshold(self):
        self.assertTrue(should_close(True, 0.99, 0.98))
        self.assertTrue(should_close(True, 0.98, 0.98))
        self.assertFalse(should_close(True, 0.979, 0.98))
        self.assertFalse(should_close(False, 0.99, 0.98))

    def test_low_threshold_never_closes_without_true(self):
        self.assertFalse(should_close(False, 0.45, 0.1))
        self.assertFalse(should_close(False, 0.11, 0.1))
        self.assertTrue(should_close(True, 0.55, 0.1))

    def test_should_suggest_close_between_thresholds(self):
        self.assertTrue(should_suggest_close(True, 0.9, 0.9, 0.98))
        self.assertTrue(should_suggest_close(True, 0.979, 0.9, 0.98))
        self.assertFalse(should_suggest_close(True, 0.98, 0.9, 0.98))
        self.assertFalse(should_suggest_close(True, 0.899, 0.9, 0.98))
        self.assertFalse(should_suggest_close(False, 0.95, 0.9, 0.98))
        self.assertFalse(should_suggest_close(True, 0.95, None, 0.98))
        self.assertFalse(should_suggest_close(True, 0.99, 0.98, 0.98))
        self.assertFalse(should_suggest_close(True, 0.99, 0.99, 0.98))


if __name__ == '__main__':
    unittest.main()
