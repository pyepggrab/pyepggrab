"""Handling of rate limited (429 Too Many Requests) responses from port.hu."""

import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

from pyepggrab.log import Log

DEFAULT_RETRY_AFTER_S = 60
"""Wait after a rate limited response without a valid `Retry-After`, in seconds.

port.hu sends `Retry-After: 60`.
"""

MAX_RETRY_AFTER_S = 300
"""Upper limit of the wait requested by a `Retry-After` header, in seconds.

Protects against unreasonable values stalling the whole run.
"""

MAX_RATE_LIMIT_RETRIES = 3
"""Retries of a rate limited request by `get()` before giving up."""


def parse_retry_after(value: str | None) -> float | None:
    """Parse the value of a `Retry-After` header into seconds to wait.

    The value is either a number of seconds or an HTTP date.
    Returns `None` if the value is missing or invalid.
    The result is limited to `0..MAX_RETRY_AFTER_S`.
    """
    if not value:
        return None

    value = value.strip()
    if value.isdecimal():
        seconds = float(value)
    else:
        try:
            retry_date = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if retry_date.tzinfo is None:
            retry_date = retry_date.replace(tzinfo=timezone.utc)
        seconds = (retry_date - datetime.now(timezone.utc)).total_seconds()

    return min(max(seconds, 0.0), MAX_RETRY_AFTER_S)


def is_rate_limited(rsp: requests.Response) -> bool:
    """Return whether `rsp` is a rate limited (429) response."""
    return rsp.status_code == requests.codes.TOO_MANY_REQUESTS


def rate_limit_wait(rsp: requests.Response) -> tuple[float, str]:
    """Return the seconds to wait after the rate limited `rsp`.

    Also returns a description of where the value comes from, for logging.
    """
    retry_after = parse_retry_after(rsp.headers.get("Retry-After"))
    if retry_after is None:
        return DEFAULT_RETRY_AFTER_S, "(no valid Retry-After received)"
    return retry_after, "as requested by the server (Retry-After)"


def get(
    url: str,
    *,
    timeout: float,
    params: dict | None = None,
) -> requests.Response:
    """GET `url`, waiting and retrying while port.hu answers 429.

    Gives up after `MAX_RATE_LIMIT_RETRIES` retries and returns the last
    response, the caller handles it like any other unsuccessful response.
    Only for the main process: it sleeps and logs directly.
    """
    log = Log.get_grabber_logger()

    rsp = requests.get(url, params=params, timeout=timeout)
    retries = 0
    while is_rate_limited(rsp) and retries < MAX_RATE_LIMIT_RETRIES:
        wait, source = rate_limit_wait(rsp)
        retries += 1
        log.warning(
            "Rate limit exceeded. Waiting %.0fs %s before retrying (%d/%d): %s",
            wait,
            source,
            retries,
            MAX_RATE_LIMIT_RETRIES,
            url,
        )
        time.sleep(wait)
        rsp = requests.get(url, params=params, timeout=timeout)

    return rsp
