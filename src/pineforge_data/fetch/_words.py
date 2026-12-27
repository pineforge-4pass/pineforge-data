"""Explain an exchange reply without exposing its raw body."""


def unreadable(title: str, reason: str) -> str:
    return f"{title} sent an answer that this command can't read ({reason})."


def page(title: str) -> str:
    return f"This isn't {title}'s answer. Does this network want you to sign in first?"


def wait_message(title: str, reason: str) -> str:
    return f"{title} asked us to wait" + (f" ({reason})" if reason else "") + "."


def retry_message(title: str, status: int, reason: str) -> str:
    cause = reason if status == 200 and reason else f"HTTP {status}"
    return f"{title} answered with an error ({cause})."


def location(title: str, reason: str) -> str:
    return f"{title} doesn't answer from this location" + (f' ("{reason}")' if reason else "") + "."
