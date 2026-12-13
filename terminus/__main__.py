import argparse
import logging
import os
import shutil
import signal
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from . import __version__
from .config import Config, ConfigError, load_config, merged_environment
from .cpu import thread_limit
from .db import Database
from .lichess import LichessClient
from .listener import Listener
from .logs import setup_logging
from .llama import Evaluator, LlamaServer
from .model import ModelError, prompt_sha256
from .modelfile import ModelFileError, ensure_model
from .modstream import ModStream
from .replies import verdict
from .worker import Worker
from .zulip import ZulipClient, ZulipError

log = logging.getLogger('terminus')


def build_evaluator(cfg: Config, db: Database) -> Evaluator:
    if cfg.llama_server_url:
        log.info('using the llama-server at %s', cfg.llama_server_url)
        return Evaluator(cfg, None)
    model_path = ensure_model(cfg, db)
    binary = shutil.which(cfg.llama_server_bin)
    if binary is None:
        raise ModelFileError(f'LLAMA_SERVER_BIN: {cfg.llama_server_bin!r} not found')
    threads = cfg.llama_threads or thread_limit()
    server = LlamaServer([binary], model_path, cfg.llama_slots, cfg.llama_ctx_per_slot, threads,
                         cfg.llama_extra_args, cfg.slot_cache_dir, cfg.model_sha256)
    server.start()
    return Evaluator(cfg, server)


def evaluate_names(evaluator: Evaluator, cfg: Config, names: list[str]) -> int:
    def one(name: str) -> str:
        try:
            answer, _ = evaluator.evaluate(name)
        except ModelError as e:
            return f'{name}: ERROR {e}'
        text = verdict(answer.found, answer.score, answer.close, cfg.close_threshold, cfg.suggest_close_threshold)
        return (f'{name}: {text} '
                f'(close={str(answer.close).lower()}, score={answer.score:.6f}, {answer.seconds:.1f} s)')

    failed = 0
    with ThreadPoolExecutor(max_workers=cfg.llama_slots) as pool:
        for line in pool.map(one, names):
            print(line, flush=True)
            failed += ' ERROR ' in line
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='terminus')
    parser.add_argument('--env-file', help='KEY=VALUE file (Docker --env-file format); environment variables win')
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    parser.add_argument('--evaluate', nargs='+', metavar='NAME', help='run the model on these usernames and exit')
    args = parser.parse_args(argv)

    try:
        cfg = load_config(merged_environment(os.environ, args.env_file))
    except (ConfigError, OSError) as e:
        print(e, file=sys.stderr)
        return 2

    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    setup_logging(cfg.log_level, cfg.log_format)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log.info('terminus %s', __version__)
    log.info('dry run: %s; threshold: %s; prompt sha256: %s', int(cfg.dry_run.get()), cfg.close_threshold,
             prompt_sha256(cfg.system_prompt.get())[:12])
    if cfg.close_threshold < 0.5:
        log.warning('CLOSE_THRESHOLD %s is below 0.5: accounts are only closed when the model answers '
                    '"close": true, so scores below 0.5 never close', cfg.close_threshold)
    if cfg.suggest_close_threshold is not None and cfg.suggest_close_threshold < cfg.close_threshold:
        log.info('suggest close threshold: %s (only when not in dry run)', cfg.suggest_close_threshold)
    else:
        log.info('suggest close: off')
    if cfg.susp_signups is None:
        log.info('suspicious signups: not configured')
    else:
        log.info('suspicious signups: %s; topic: %s; max queue: %d', 'on' if cfg.susp_signups.get() else 'off',
                 cfg.susp_signups_topic, cfg.susp_signups_max_queue)

    db = Database(cfg.db_path)
    evaluator = None
    stop = threading.Event()
    try:
        if args.evaluate:
            evaluator = build_evaluator(cfg, db)
            evaluator.warm_up()
            return evaluate_names(evaluator, cfg, args.evaluate)

        zulip = ZulipClient(cfg)
        lichess = LichessClient(cfg)
        me = zulip.me()
        log.info('Zulip bot: %s (user id %d); Lichess token: %s', me.full_name, me.user_id,
                 'yes' if lichess.can_close else 'no')
        if lichess.can_close:
            missing = lichess.missing_scopes()
            if missing is None:
                log.error('LICHESS_TOKEN is not valid according to Lichess')
            elif missing:
                log.error('LICHESS_TOKEN lacks scope(s) %s: closing needs web:mod, mod notes need note:write',
                          ', '.join(missing))
        evaluator = build_evaluator(cfg, db)
        wake = threading.Event()
        listener = Listener(cfg, Database(cfg.db_path), zulip, lichess, me, wake)
        threading.Thread(target=listener.run, args=(stop,), name='listener', daemon=True).start()
        if cfg.susp_signups is not None:
            mod_stream = ModStream(cfg, Database(cfg.db_path), wake)
            threading.Thread(target=mod_stream.run, args=(stop,), name='modstream', daemon=True).start()
        evaluator.warm_up()
        Worker(cfg, db, evaluator, zulip, lichess, wake).run(stop)
        return 0
    except (ModelFileError, ModelError, ZulipError) as e:
        log.error('%s', e)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        stop.set()
        if evaluator:
            evaluator.close()
        db.close()


if __name__ == '__main__':
    sys.exit(main())
