"""The sink for what an omnara action prints through Python's streams: the token is replaced by `[token]`.

`guarded(run)` wraps an action's `run`. It reads the token once, at the start, and pins that value for the
API client's auth and for redaction alike. While the action runs, `sys.stdout` and `sys.stderr` are
buffered; on the way out the buffers are written with the token replaced, and a `PrjError` raised by the
action is rebuilt the same way (message, details, hint, code, subject) before prj core prints it. An
unexpected exception is reduced to its type name. `_action` in `__init__.py` applies this to every action.

What it does NOT cover: direct file-descriptor writes (`os.write`, subprocess output inherited from the
terminal), and anything printed outside the action by argparse or prj core, such as an argument value the
user typed. Those belong to prunejuice. Actions must print through Python's `print`/`sys.stdout`/`sys.stderr`.
A token shorter than `api.MIN_TOKEN` is refused before use, so it is never redacted (replacing a short
string would corrupt the output).
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
from collections.abc import Callable

from prunejuice.errors import PrjError

from .api import MIN_TOKEN, raw_token, release_token, snapshot_token

PLACEHOLDER = "[token]"


def redactor(token: str) -> Callable[[str], str]:
    """A function replacing `token` (plain and JSON-escaped) in text; identity when there is none."""
    if len(token) < MIN_TOKEN:  # none, or one that is refused before it is ever sent
        return lambda text: text
    forms = sorted({token, json.dumps(token)[1:-1]}, key=len, reverse=True)

    def redact(text: str) -> str:
        for form in forms:
            text = text.replace(form, PLACEHOLDER)
        return text

    return redact


def scrub_error(exc: PrjError, redact: Callable[[str], str]) -> PrjError:
    clean = PrjError(
        redact(exc.code),
        redact(exc.message),
        hint=redact(exc.hint),
        exit=exc.exit,
        subject=redact(exc.subject),
        details=[redact(d) for d in exc.details],
    )
    clean.__cause__ = None
    return clean


def guarded(run: Callable) -> Callable:
    def wrapper(*args, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        failure: PrjError | None = None
        result = None
        pinned = snapshot_token()
        token = raw_token()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                result = run(*args, **kwargs)
        except PrjError as exc:
            failure = exc
        except (KeyboardInterrupt, SystemExit, BrokenPipeError):
            raise
        except Exception as exc:  # the type only: a message could carry the token
            failure = PrjError("plugin-crashed", f"omnara: {type(exc).__name__}", exit=1)
        finally:
            redact = redactor(token)
            release_token(pinned)
            sys.stdout.write(redact(out.getvalue()))
            sys.stderr.write(redact(err.getvalue()))
        if failure is not None:
            raise scrub_error(failure, redact) from None
        return result

    return wrapper
