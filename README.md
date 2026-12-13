# Terminus

A Zulip bot for Lichess moderators. It checks flagged usernames with a local LLM (llama.cpp on CPU) and closes
accounts whose names are clearly inappropriate.

## What it does

- **Watcher messages** in `WATCHER_STREAM`: every flagged username is evaluated.
  - Score ≥ `CLOSE_THRESHOLD`: closes the account, adds the mod note "Closed for username" and moves the message to
    `CLOSED_TOPIC`.
  - Score ≥ `SUGGEST_CLOSE_THRESHOLD`: only reacts with :ban: and leaves the decision to moderators.
- **New `/username` topics** in `USERNAMES_STREAM`: replies with the result, e.g.
  `Found: "…" — score: 99.2% :ban:` (:ban: = closes, :-1: = suggests a close).
- **Suspicious signups** (optional, lowest priority): new accounts that Lichess flags with `suspIp` in its mod event
  stream are evaluated too.
  - Score ≥ `CLOSE_THRESHOLD`: closes the account, adds the mod note and posts the result in `CLOSED_TOPIC`; in dry
    run it only posts the result with :ban: in `SUSP_SIGNUPS_TOPIC` (both in `WATCHER_STREAM`).
  - Score ≥ `SUGGEST_CLOSE_THRESHOLD`: posts the result with :-1: in `SUSP_SIGNUPS_TOPIC`.
  - If Watcher reports the name before the evaluation is finished, its message is handled as usual and nothing is
    posted for the signup. Each name is queued once, even if the stream repeats it. When
    more than `SUSP_SIGNUPS_MAX_QUEUE` signups wait, the oldest are skipped.
- **Commands**, in any topic of both streams:
  - `@Terminus explain <username>`: the result for an existing account (`name`, `@name`, `/name` or a profile link);
  - `@Terminus status`: counts for the last 24 hours, the average time per name and the running version.
- **Dry run** (the default): nothing is closed or moved; Watcher messages that would be closed get :ban:.

A score counts only when the model also answered "close". Each username is evaluated once; results and queued jobs
are kept in SQLite and survive restarts.

## Configuration

Environment variables only. [terminus.env.example](terminus.env.example) has the usual set in Docker `--env-file`
format (`KEY=value`, no quotes). Streams and topics are names, not ids.

**Secrets** (`ZULIP_API_KEY`, `LICHESS_TOKEN`, `SYSTEM_PROMPT`) are given either as the value or as `<NAME>_FILE`
with a file path. A file is re-read when it changes, so a secret can be rotated without a restart. In Kubernetes,
mount secret files without `subPath`, otherwise updates don't reach the pod.

| Variable | Default | |
|---|---|---|
| `ZULIP_URL`, `ZULIP_BOT_EMAIL`, `ZULIP_API_KEY` | required | the bot account |
| `WATCHER_STREAM`, `WATCHER_SENDER_EMAIL` | required | where Watcher posts, and its sender |
| `WATCHER_TOPIC`, `WATCHER_TOPIC_PREFIX` | required | Watcher topics: this name, or `<prefix>: …` |
| `WATCHER_PROCESSED_TOPIC` | required | ignored: messages moderators have handled |
| `CLOSED_TOPIC` | required | where messages about closed accounts are moved |
| `USERNAMES_STREAM` | required | stream with the `/username` topics |
| `SYSTEM_PROMPT` | required | the model prompt (secret) |
| `MODEL_URL`, `MODEL_SHA256` | required | GGUF model, downloaded to `DATA_DIR/models` when missing or the hash differs; or `MODEL_PATH` to an existing file |
| `LICHESS_TOKEN` | | needed for `DRY_RUN=0`; scopes `web:mod` and `note:write`; the account needs the permissions "Close/reopen account" and "Mod notes" |
| `DRY_RUN` | `1` | `0` closes accounts. Or `DRY_RUN_FILE`: a file with `1` or `0`, re-read before each job; missing or unreadable counts as `1` |
| `CLOSE_THRESHOLD` | `0.98` | |
| `SUGGEST_CLOSE_THRESHOLD` | off | used only below `CLOSE_THRESHOLD` and without dry run |
| `SUSP_SIGNUPS` | `0` | `1` reads the Lichess mod event stream; needs a `LICHESS_TOKEN` of an account with the Admin permission. Or `SUSP_SIGNUPS_FILE`: a file with `1` or `0`, re-read while running; missing or unreadable counts as `0` |
| `SUSP_SIGNUPS_TOPIC` | | required with `SUSP_SIGNUPS`: where dry-run and suggested signups are posted in `WATCHER_STREAM` |
| `SUSP_SIGNUPS_MAX_QUEUE` | `200` | waiting signups; above this the oldest are skipped |
| `LLAMA_SLOTS` | `1` | parallel requests; more don't help on CPU and cost ~0.6 GB each |
| `LLAMA_THREADS` | the CPU limit, at most the physical cores | more threads than physical cores (hyperthreads) don't help and usually slow it down |
| `LLAMA_SERVER_URL` | | use a running llama-server instead of starting `LLAMA_SERVER_BIN` (`llama-server`) |
| `LLAMA_CTX_PER_SLOT`, `LLAMA_EXTRA_ARGS` | `4096`, none | |
| `LICHESS_URL` | `https://lichess.org` | |
| `DATA_DIR` | `data`, `/data` in the image | database, model, prompt cache |
| `LOG_LEVEL` | `INFO` | |
| `TERMINUS_VERSION` | `dev`, the release version in published images | shown at startup, in `status` and by `--version`; set by the image build |
| `LOG_FORMAT` | `json` | `json`: one JSON object per line on stderr (`time`, `level`, `logger`, `version`, `msg`, plus fields such as `username`, `source`, `score`, `outcome`), for Alloy/Loki; `text` for reading in a terminal |

## Deployment

```sh
docker build -t terminus .
docker run -d --name terminus --env-file terminus.env -v terminus-data:/data \
  -v /path/to/system_prompt.md:/run/secrets/system_prompt:ro terminus
```

- linux/amd64. The image contains no model and no prompt, runs as uid 10001 and works with a read-only root
  filesystem if `/tmp` is writable.
- **Run exactly one instance**: two would handle the same messages. In Kubernetes: 1 replica, `strategy: Recreate`.
- **Memory**: limit ~8.5 GiB with 1 slot. **CPU**: more cores = faster, about 70 s per name on 6 cores. A CPU
  limit above the node's physical cores doesn't make it faster.
- **Persistent `/data`**: ≥ 10 GB (7.2 GB model, 0.8 GB prompt cache, database). The first start downloads the model
  and fills the prompt cache (~8 min on 6 cores); later starts restore the cache in a second.
- **Network**: outgoing only, to Zulip, Lichess and the model download host.
- **Zulip**: a generic bot subscribed to both streams and allowed to move messages in `WATCHER_STREAM`; if a move
  fails, Terminus posts a note in that topic instead.
- `docker build --target test .` runs the unit tests in the image.

## Development

Python 3.12+, standard library only.

```sh
python -m terminus --env-file test.env                      # environment variables override the file
python -m terminus --env-file test.env --evaluate NAME ...  # evaluate names and exit
python -m unittest discover -s tests -t .
```

## License

[AGPL-3.0-or-later](LICENSE).

## About the name

Terminus was the Roman god of boundaries. He guarded the borders, and legend says he would not make way even for
Jupiter. This one guards Lichess the same way: names with bad intentions don't get in. They get terminated.

![Terminus](docs/terminus.jpg)
