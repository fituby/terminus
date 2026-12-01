import tempfile
from pathlib import Path

from terminus.config import Config, load_config


def base_env(tmp: Path) -> dict[str, str]:
    prompt = tmp / 'prompt.md'
    prompt.write_text('Answer {"close": true, "found": "..."}', encoding='utf-8')
    model = tmp / 'model.gguf'
    model.write_bytes(b'gguf')
    return {
        'ZULIP_URL': 'https://zulip.example.org/',
        'ZULIP_BOT_EMAIL': 'terminus-bot@zulip.example.org',
        'ZULIP_API_KEY': 'key',
        'WATCHER_STREAM': 'mod-notify',
        'WATCHER_SENDER_EMAIL': 'watcher-bot@zulip.example.org',
        'WATCHER_TOPIC': 'Watcher notifications',
        'WATCHER_TOPIC_PREFIX': 'Watcher',
        'WATCHER_PROCESSED_TOPIC': 'Watcher: processed',
        'CLOSED_TOPIC': 'Terminus: closed accounts',
        'USERNAMES_STREAM': 'usernames-stream',
        'LICHESS_TOKEN': 'lip_token',
        'MODEL_PATH': str(model),
        'SYSTEM_PROMPT_FILE': str(prompt),
        'DATA_DIR': str(tmp / 'data'),
    }


def make_config() -> Config:
    tmp = Path(tempfile.mkdtemp())
    return load_config(base_env(tmp))
