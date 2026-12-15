import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest import mock

import requests

from pyepggrab.grabbers.hu_porthu import request_proc
from pyepggrab.grabbers.hu_porthu.rate_limit import DEFAULT_RETRY_AFTER_S
from pyepggrab.grabbers.hu_porthu.request_proc import ProcessCtx

NS = 1_000_000_000

PROGJSON = [
    {
        "id": "event-tv-1-1",
        "title": "Title",
        "start_datetime": "2026-12-13T10:00:00+01:00",
        "end_datetime": "2026-12-13T11:00:00+01:00",
        "film_url": "/adatlap/film/tv/title/event-tv-1-1/movie-1",
    },
]


class TestRateLimit(unittest.TestCase):
    def setUp(self) -> None:
        ProcessCtx.target_interval_ns = 1 * NS
        ProcessCtx.last = 0
        ProcessCtx.not_before = 0
        ProcessCtx.tag = "[test]"

    @mock.patch.object(request_proc.time, "sleep")
    @mock.patch.object(request_proc.time, "monotonic_ns")
    def test_interval(self, monotonic_ns: mock.Mock, sleep: mock.Mock) -> None:
        ProcessCtx.last = 100 * NS
        monotonic_ns.return_value = 100 * NS + NS // 4

        ProcessCtx._do_rate_limit()

        sleep.assert_called_once_with(0.75)

    @mock.patch.object(request_proc.time, "sleep")
    @mock.patch.object(request_proc.time, "monotonic_ns")
    def test_no_wait_needed(self, monotonic_ns: mock.Mock, sleep: mock.Mock) -> None:
        ProcessCtx.last = 100 * NS
        monotonic_ns.return_value = 102 * NS

        ProcessCtx._do_rate_limit()

        sleep.assert_not_called()

    @mock.patch.object(request_proc.time, "sleep")
    @mock.patch.object(request_proc.time, "monotonic_ns")
    def test_not_before(self, monotonic_ns: mock.Mock, sleep: mock.Mock) -> None:
        ProcessCtx.last = 100 * NS
        ProcessCtx.not_before = 160 * NS
        monotonic_ns.return_value = 102 * NS

        ProcessCtx._do_rate_limit()

        sleep.assert_called_once_with(58)

    def _gen_programs_with_response(self, status: int, headers: dict) -> None:
        rsp = requests.Response()
        rsp.status_code = status
        rsp.headers.update(headers)
        rsp._content = b""
        ProcessCtx.session = mock.Mock()
        ProcessCtx.session.get.return_value = rsp

        with (
            mock.patch.object(request_proc.time, "sleep"),
            mock.patch.object(request_proc.time, "monotonic_ns") as monotonic_ns,
        ):
            monotonic_ns.return_value = 1000 * NS
            self.result = ProcessCtx.gen_programs(PROGJSON[0]["film_url"], PROGJSON)

    def test_429_with_retry_after(self) -> None:
        self._gen_programs_with_response(429, {"Retry-After": "60"})

        self.assertTrue(self.result.retry)
        self.assertTrue(self.result.failed)
        self.assertEqual(len(self.result.result), 1)
        self.assertEqual(ProcessCtx.not_before, 1060 * NS)
        # the configured rate is kept, only the next request is delayed
        self.assertEqual(ProcessCtx.target_interval_ns, 1 * NS)
        self.assertTrue(any("Waiting 60s" in msg for _, msg in self.result.logs))

    def test_429_with_retry_after_date(self) -> None:
        date = datetime.now(timezone.utc) + timedelta(seconds=30)
        self._gen_programs_with_response(
            429,
            {"Retry-After": format_datetime(date, usegmt=True)},
        )

        self.assertAlmostEqual(
            (ProcessCtx.not_before - 1000 * NS) / NS,
            30,
            delta=2,
        )

    def test_429_without_retry_after(self) -> None:
        self._gen_programs_with_response(429, {})

        self.assertTrue(self.result.retry)
        self.assertEqual(ProcessCtx.not_before, (1000 + DEFAULT_RETRY_AFTER_S) * NS)
        self.assertEqual(ProcessCtx.target_interval_ns, 1 * NS)
        self.assertTrue(
            any("no valid Retry-After" in msg for _, msg in self.result.logs),
        )


if __name__ == "__main__":
    unittest.main()
