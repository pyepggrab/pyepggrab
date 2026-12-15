import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

import requests

from pyepggrab.grabbers.hu_porthu import rate_limit
from pyepggrab.grabbers.hu_porthu.rate_limit import (
    DEFAULT_RETRY_AFTER_S,
    MAX_RATE_LIMIT_RETRIES,
    MAX_RETRY_AFTER_S,
    parse_retry_after,
)

URL = "https://port.hu/tvapi"


def response(status: int, headers: dict | None = None) -> requests.Response:
    rsp = requests.Response()
    rsp.status_code = status
    rsp.headers.update(headers or {})
    rsp._content = b""
    return rsp


class TestParseRetryAfter(unittest.TestCase):
    def test_seconds(self) -> None:
        self.assertEqual(parse_retry_after("60"), 60)
        self.assertEqual(parse_retry_after(" 5 "), 5)
        self.assertEqual(parse_retry_after("0"), 0)

    def test_seconds_capped(self) -> None:
        self.assertEqual(parse_retry_after("100000"), MAX_RETRY_AFTER_S)

    def test_http_date_in_future(self) -> None:
        date = datetime.now(timezone.utc) + timedelta(seconds=120)
        seconds = parse_retry_after(format_datetime(date, usegmt=True))
        self.assertIsNotNone(seconds)
        assert seconds is not None
        self.assertAlmostEqual(seconds, 120, delta=2)

    def test_http_date_in_past(self) -> None:
        date = datetime.now(timezone.utc) - timedelta(seconds=120)
        self.assertEqual(parse_retry_after(format_datetime(date, usegmt=True)), 0)

    def test_invalid(self) -> None:
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after(""))
        self.assertIsNone(parse_retry_after("soon"))
        self.assertIsNone(parse_retry_after("-5"))
        self.assertIsNone(parse_retry_after("1.5"))


@mock.patch.object(rate_limit.time, "sleep")
@mock.patch.object(rate_limit.requests, "get")
class TestGet(unittest.TestCase):
    def test_ok(self, get: mock.Mock, sleep: mock.Mock) -> None:
        get.return_value = response(200)

        rsp = rate_limit.get(URL, timeout=10, params={"a": "b"})

        self.assertEqual(rsp.status_code, 200)
        get.assert_called_once_with(URL, params={"a": "b"}, timeout=10)
        sleep.assert_not_called()

    def test_retry_after_429(self, get: mock.Mock, sleep: mock.Mock) -> None:
        get.side_effect = [response(429, {"Retry-After": "5"}), response(200)]

        with self.assertLogs(level="WARNING") as logs:
            rsp = rate_limit.get(URL, timeout=10)

        self.assertEqual(rsp.status_code, 200)
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(5)
        self.assertIn("Waiting 5s", logs.output[0])

    def test_429_without_retry_after(self, get: mock.Mock, sleep: mock.Mock) -> None:
        get.side_effect = [response(429), response(200)]

        with self.assertLogs(level="WARNING"):
            rate_limit.get(URL, timeout=10)

        sleep.assert_called_once_with(DEFAULT_RETRY_AFTER_S)

    def test_gives_up(self, get: mock.Mock, sleep: mock.Mock) -> None:
        get.return_value = response(429, {"Retry-After": "1"})

        with self.assertLogs(level="WARNING"):
            rsp = rate_limit.get(URL, timeout=10)

        self.assertEqual(rsp.status_code, 429)
        self.assertEqual(get.call_count, MAX_RATE_LIMIT_RETRIES + 1)
        self.assertEqual(sleep.call_count, MAX_RATE_LIMIT_RETRIES)

    def test_other_error_not_retried(self, get: mock.Mock, sleep: mock.Mock) -> None:
        get.return_value = response(500)

        rsp = rate_limit.get(URL, timeout=10)

        self.assertEqual(rsp.status_code, 500)
        get.assert_called_once()
        sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
