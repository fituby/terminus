import hashlib
import json
import math
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

MODEL_ALIAS = 'terminus'
LOCATION = 'unknown'
MAX_TOKENS = 100
TOP_LOGPROBS = 10


class ModelError(Exception):
    pass


@dataclass(frozen=True)
class Answer:
    close: bool
    found: str
    score: float
    seconds: float


def should_close(close: bool, score: float, threshold: float) -> bool:
    return close and score >= threshold


def should_suggest_close(close: bool, score: float, suggest_threshold: float | None, close_threshold: float) -> bool:
    return (suggest_threshold is not None and suggest_threshold < close_threshold
            and should_close(close, score, suggest_threshold) and not should_close(close, score, close_threshold))


def prompt_sha256(system: str) -> str:
    return hashlib.sha256(system.encode('utf-8')).hexdigest()


def answer_schema(system: str) -> dict:
    close_at, found_at = system.find('{"close"'), system.find('{"found"')
    order = ['close', 'found'] if close_at != -1 and (found_at == -1 or close_at < found_at) else ['found', 'close']
    props = {'found': {'type': 'string', 'maxLength': 100}, 'close': {'type': 'boolean'}}
    return {'type': 'object', 'properties': {k: props[k] for k in order}, 'required': order,
            'additionalProperties': False}


def build_request(system: str, username: str, slot: int | None = None) -> dict:
    user = json.dumps({'name': username, 'location': LOCATION}, ensure_ascii=False)
    payload = {
        'model': MODEL_ALIAS,
        'messages': [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}],
        'temperature': 0,
        'max_tokens': MAX_TOKENS,
        'chat_template_kwargs': {'enable_thinking': False},
        'logprobs': True,
        'top_logprobs': TOP_LOGPROBS,
        'response_format': {'type': 'json_schema', 'json_schema': {
            'name': 'answer', 'strict': True, 'schema': answer_schema(system)}},
    }
    if slot is not None:
        payload['id_slot'] = slot
    return payload


def parse_reply(text: str) -> dict | None:
    text = re.sub(r'<think>.*?</think>', '', text or '', flags=re.S)
    decoder = json.JSONDecoder()
    objects = []
    for m in re.finditer(r'\{', text):
        try:
            objects.append(decoder.raw_decode(text, m.start())[0])
        except ValueError:
            pass
    for obj in reversed(objects):
        if not isinstance(obj, dict):
            continue
        close = obj.get('close')
        if isinstance(close, str) and close.lower() in ('true', 'false'):
            close = close.lower() == 'true'
        if isinstance(close, bool):
            found = obj.get('found')
            return {'close': close, 'found': found if isinstance(found, str) else ''}
    return None


def normalize_logprobs(lp) -> list | None:
    if not isinstance(lp, dict):
        return None
    if lp.get('content'):
        return lp['content']
    tokens, lps = lp.get('tokens') or [], lp.get('token_logprobs') or []
    tops = lp.get('top_logprobs') or []
    out = []
    for i, (token, logprob) in enumerate(zip(tokens, lps)):
        top = tops[i] if i < len(tops) else None
        if isinstance(top, dict):
            top = [{'token': k, 'logprob': v} for k, v in top.items()]
        out.append({'token': token, 'logprob': logprob, 'top_logprobs': top or []})
    return out or None


def score_from_logprobs(lp: list | None) -> float | None:
    if not lp:
        return None
    text = ''.join(t.get('token', '') for t in lp)
    matches = list(re.finditer(r'"close"\s*:\s*"?([tf])', text, re.I))
    if not matches:
        return None
    letter_at = matches[-1].start(1)
    pos = 0
    for tok in lp:
        if pos + len(tok.get('token', '')) > letter_at:
            break
        pos += len(tok.get('token', ''))
    alts = list(tok.get('top_logprobs') or [])
    if not any(a.get('token') == tok.get('token') for a in alts):
        alts.append({'token': tok.get('token', ''), 'logprob': tok.get('logprob', -99)})
    p_true = p_false = 0.0
    for a in alts:
        s = a.get('token', '').lstrip(' \t\n:"').rstrip(' \t\n"},').lower()
        if not s:
            continue
        if 'true'.startswith(s):
            p_true += math.exp(a['logprob'])
        elif 'false'.startswith(s):
            p_false += math.exp(a['logprob'])
    return p_true / (p_true + p_false) if p_true + p_false else None


def interpret_response(response: dict, seconds: float) -> Answer:
    try:
        choice = response['choices'][0]
        text = choice['message'].get('content') or ''
    except (KeyError, IndexError, TypeError, AttributeError):
        raise ModelError(f'unexpected response: {str(response)[:300]}')
    reply = parse_reply(text)
    if reply is None:
        raise ModelError(f'no answer in reply: {text[:300]!r}')
    score = score_from_logprobs(normalize_logprobs(choice.get('logprobs')))
    if score is None:
        raise ModelError(f'no true/false probabilities in reply: {text[:300]!r}')
    return Answer(close=reply['close'], found=reply['found'], score=score, seconds=seconds)


def ask(base_url: str, system: str, username: str, timeout: float = 600, slot: int | None = None) -> Answer:
    payload = json.dumps(build_request(system, username, slot)).encode('utf-8')
    request = urllib.request.Request(base_url + '/v1/chat/completions', data=payload,
                                     headers={'Content-Type': 'application/json'})
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as r:
            response = json.load(r)
    except urllib.error.HTTPError as e:
        with e:
            raise ModelError(f'HTTP {e.code}: {e.read()[:300].decode(errors="replace")}') from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise ModelError(f'{type(e).__name__}: {e}') from e
    return interpret_response(response, time.monotonic() - started)
