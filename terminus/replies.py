from .model import should_close, should_suggest_close


def percent(score: float) -> str:
    if score > 0.9:
        return f'{int(score * 1000 + 0.5) / 10:.1f}%'
    return f'{int(score * 100 + 0.5)}%'


def verdict(found: str, score: float, close: bool, threshold: float, suggest_threshold: float | None = None) -> str:
    text = f'Found: "{" ".join(found.split())}" — score: {percent(score)}'
    if should_close(close, score, threshold):
        return text + ' :ban:'
    if should_suggest_close(close, score, suggest_threshold, threshold):
        return text + ' :-1:'
    return text


def explain_reply(username: str, user_id: str, found: str, score: float, close: bool, threshold: float,
                  lichess_url: str, suggest_threshold: float | None = None) -> str:
    return f'[{username}]({lichess_url}/@/{user_id}?mod): ' + verdict(found, score, close, threshold,
                                                                      suggest_threshold)


def closed_reply(username: str, user_id: str, found: str, score: float, lichess_url: str) -> str:
    return f'[{username}]({lichess_url}/@/{user_id}?mod): ' + verdict(found, score, False, 1.0)


def no_account_reply(username: str) -> str:
    return f'No Lichess account: {username}'


def lichess_unavailable_reply(username: str) -> str:
    return f"Couldn't check Lichess for {username}, please try again later"


def move_failed_note(username: str, error: str) -> str:
    return f"Couldn't move the message about {username}: {error}"


def status_reply(seen: int, evaluated: int, dry_run: bool, average_seconds: float | None = None,
                 version: str | None = None, signups: tuple[int, int, bool] | None = None) -> str:
    accounts = 'account' if seen == 1 else 'accounts'
    text = f'Last 24 h: {seen} {accounts} seen, {evaluated} evaluated'
    if average_seconds is not None:
        text += f' (avg {int(average_seconds + 0.5)} s)'
    if signups is not None:
        signups_seen, signups_evaluated, enabled = signups
        text += (f'; suspicious signups{"" if enabled else " (off)"}: {signups_seen} seen, '
                 f'{signups_evaluated} evaluated')
    if dry_run:
        text += ' / dry run'
    if version:
        text += f' / version {version}'
    return text
