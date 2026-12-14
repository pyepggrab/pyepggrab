"""retrieving and parsing extended program inforamtion from port.hu."""

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from logging import WARNING
from multiprocessing import Queue

import requests

from pyepggrab.grabbers.hu_porthu.use_ip_adapter import UseIPAdapter
from pyepggrab.grabbers.hu_porthu.utils import to_absolute_porturl
from pyepggrab.grabbers.hu_porthu.xml_utils import create_xprogramme
from pyepggrab.xmltv import XmltvProgramme

DEFAULT_RETRY_AFTER_S = 60
"""Wait after a rate limited response without a valid `Retry-After`, in seconds.

port.hu sends `Retry-After: 60`.
"""

MAX_RETRY_AFTER_S = 300
"""Upper limit of the wait requested by a `Retry-After` header, in seconds.

Protects against unreasonable values stalling the whole run.
"""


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


@dataclass
class ProcResult:
    """Result of a program retrieving process."""

    result: list[XmltvProgramme]
    failed: bool
    retry: bool = False
    logs: list[tuple[int, str]] = field(default_factory=list)


class ProcessCtx:
    """Every subprocess has its own context and reuses it."""

    session: requests.Session
    target_interval_ns: float
    last: int
    not_before: int
    tag: str

    @classmethod
    def init_context(
        cls,
        rate_limit: int,
        interval: int,
        ip_queue: "Queue[str]",
    ) -> None:
        """Initialize the request session for a process.

        :param rate_limit: amount of requests allowed per `interval`
        :param interval: time windows of the `rate_limit`
        :param ip_queue: queue of ip addresses that used by this process to
        communicate (only 1 used)

        Only executed in other processes not in the main process.
        """
        cls.session = requests.Session()

        port_ip = ip_queue.get()
        use_ip_adepter = UseIPAdapter({"port.hu": port_ip})
        cls.session.mount("http://", use_ip_adepter)
        cls.session.mount("https://", use_ip_adepter)

        cls.target_interval_ns = interval / rate_limit * 1_000_000_000
        cls.last = time.monotonic_ns()
        cls.not_before = 0
        cls.tag = cls._ipv4_to_tag(port_ip)

    @classmethod
    def gen_programs(cls, url: str, json: list[dict]) -> ProcResult:
        """Generate XMLTV programs from the `json` and by querying the `url`.

        Only executed in other processes not in the main process.
        """
        cls._do_rate_limit()

        if not cls.session:
            msg = "RequestProcess.session missing"
            raise TypeError(msg)

        logs = []

        try:
            rsp = cls.session.get(
                to_absolute_porturl(url),
                timeout=30,
            )
        except requests.Timeout:
            logs = [
                (
                    WARNING,
                    f"{cls.tag} Request timeout. Url: {url}. ",
                ),
            ]
            return ProcResult(
                create_xprogramme(json),
                failed=True,
                retry=True,
                logs=logs,
            )
        except requests.exceptions.ConnectionError as e:
            logs = [
                (
                    WARNING,
                    f"{cls.tag} {e.strerror}. Url: {url}. ",
                ),
            ]
            return ProcResult(
                create_xprogramme(json),
                failed=True,
                retry=True,
                logs=logs,
            )

        if rsp.status_code == requests.codes.OK:
            return ProcResult(create_xprogramme(json, rsp), failed=False)

        if rsp.status_code == requests.codes.TOO_MANY_REQUESTS:
            retry_after = parse_retry_after(rsp.headers.get("Retry-After"))
            source = "as requested by the server (Retry-After)"
            if retry_after is None:
                retry_after = DEFAULT_RETRY_AFTER_S
                source = "(no valid Retry-After received)"
            cls.not_before = time.monotonic_ns() + int(retry_after * 1_000_000_000)
            logs.append(
                (
                    WARNING,
                    (
                        f"{cls.tag} Rate limit exceeded. "
                        "You may consider adjusting the rate limit. "
                        f"Waiting {retry_after:.0f}s before the next request "
                        f"{source}"
                    ),
                ),
            )
            return ProcResult(
                create_xprogramme(json),
                failed=True,
                logs=logs,
                retry=True,
            )

        logs = [
            (
                WARNING,
                (
                    f"{cls.tag} Response code indicating failure: {rsp.status_code}. "
                    f"Retrieving program details failed. Url: {rsp.url} "
                    "Using basic information."
                ),
            ),
        ]
        return ProcResult(create_xprogramme(json), failed=True, logs=logs)

    @classmethod
    def _ipv4_to_tag(cls, ip: str) -> str:
        """Convert an IPv4 address to a log tag."""
        return "[" + ".".join(ip.split(".")[2:]) + "]"

    @classmethod
    def _do_rate_limit(cls) -> None:
        """Sleep to reach the target request rate and to obey `Retry-After`."""
        next_allowed = max(cls.last + cls.target_interval_ns, cls.not_before)
        wait_ns = next_allowed - time.monotonic_ns()
        if wait_ns > 0:
            time.sleep(wait_ns / 1_000_000_000)

        cls.last = time.monotonic_ns()
