# -*- coding: utf-8 -*-
"""The wait between the press of Post and the closing of the posting tab.

THE DEFECT, found 25 Dec 2026 before a film was ever posted. LinkedIn uploads
the video from the posting tab after the click. The wait slept with time.sleep,
during which Playwright delivers no event, so it never saw an upload finish and
ended on its own timers, about 135 s after Post, for a video of any size. The
tab then closed. A 1 GB film still uploading would have been cut off, and the
post could still have been read back as posted.

The fake page has its own clock and keeps the one property that matters: events
reach the handlers only inside a Playwright call, never inside time.sleep. No
browser is opened here.
"""
import contextlib
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cc_linkedin as C

MB = 1000 * 1000
DMS = "https://www.linkedin.com/dms-uploads/part-%d"


class Response(object):
    def __init__(self, status):
        self.status = status


class Request(object):
    def __init__(self, url, size, status=201, method="PUT"):
        self.url, self.size, self.status, self.method = url, size, status, method

    def all_headers(self):
        return {"content-length": str(self.size)}

    def response(self):
        return Response(self.status)


class FakePage(object):
    """`script` is a list of (seconds after the click, event, request)."""

    def __init__(self, script):
        self.now, self.script, self.handlers = 1000.0, script, {}
        self.waiting = None
        self.first = self

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    def time(self):
        return self.now

    def sleep(self, seconds):               # time passes and nothing is delivered
        self.now += seconds
        if self.now > 20000:
            raise AssertionError("the wait never ended")

    def deliver(self):
        while self.waiting and self.waiting[0][0] <= self.now:
            _, event, request = self.waiting.pop(0)
            for fn in self.handlers.get(event, []):
                fn(request)

    def wait_for_timeout(self, ms):
        self.sleep(ms / 1000.0)
        self.deliver()

    def wait_for_selector(self, selector, **k):
        self.deliver()

    def locator(self, selector):
        return self

    get_by_role = lambda self, *a, **k: self

    def count(self):
        return 1

    def click(self, timeout=None):
        self.waiting = sorted(((self.now + t, e, r) for t, e, r in self.script), key=lambda x: x[0])


def upload(size, parts, seconds_each, start=1, answer="requestfinished", status=201):
    """A video of `size` in `parts` requests, one after the other."""
    events, t = [], start
    for n in range(parts):
        r = Request(DMS % n, size // parts, status)
        events += [(t, "request", r), (t + seconds_each, answer, r)]
        t += seconds_each
    return events


def submit(script, video_bytes):
    """submit() against the fake; (exit code or None, seconds it took, what it printed)."""
    page, out, code = FakePage(script), io.StringIO(), None
    lp = C.Page.__new__(C.Page)
    lp.page, lp.video_bytes = page, video_bytes
    clock = mock.Mock(time=page.time, sleep=page.sleep, strftime=C.time.strftime)
    with mock.patch.object(C, "time", clock), contextlib.redirect_stdout(out):
        try:
            lp.submit("Post", "x")
        except SystemExit as stop:
            code = stop.code
    return code, page.now - 1000, out.getvalue()


class UploadWait(unittest.TestCase):
    def assert_unconfirmed(self, code, said):
        # The Reposter reads "Post clicked" with a FAIL as unconfirmed.
        self.assertEqual(code, 1, said)
        self.assertIn("Post clicked", said)
        self.assertIn("FAIL Post was clicked but the video's upload did not finish", said)

    def test_a_slow_film_in_parts_keeps_the_tab_open_until_its_last_byte(self):
        code, took, said = submit(upload(1000 * MB, 250, 6), 1000 * MB)     # 25 minutes
        self.assertIsNone(code, said)
        self.assertGreaterEqual(took, 1500)
        self.assertLess(took, 1600)

    def test_a_slow_film_in_one_request_is_waited_for_too(self):
        code, took, said = submit(upload(1000 * MB, 1, 850), 1000 * MB)
        self.assertIsNone(code, said)
        self.assertGreaterEqual(took, 850)

    def test_an_upload_that_stalls_half_way_is_unconfirmed(self):
        code, took, said = submit(upload(1000 * MB, 250, 2)[:250], 1000 * MB)
        self.assert_unconfirmed(code, said)
        self.assertIn("500.0 of 1000.0 MB", said)
        self.assertLess(took, 250 + 330)

    def test_a_lost_last_answer_is_unconfirmed(self):
        code, _, said = submit(upload(100 * MB, 25, 2)[:-1], 100 * MB)
        self.assert_unconfirmed(code, said)
        self.assertIn("96.0 of 100.0 MB", said)

    def test_failed_and_refused_requests_are_not_progress(self):
        for answer, status in (("requestfailed", 0), ("requestfinished", 500)):
            code, _, said = submit(upload(100 * MB, 400, 10, answer=answer, status=status), 100 * MB)
            self.assert_unconfirmed(code, said)
            self.assertIn(" 0.0 of 100.0 MB", said)

    def test_a_part_that_fails_and_is_sent_again_counts_once(self):
        first = Request(DMS % 0, 50 * MB)
        again, last = Request(DMS % 0, 50 * MB), Request(DMS % 1, 50 * MB)
        code, took, said = submit([(1, "request", first), (5, "requestfailed", first), (6, "request", again),
                                   (20, "requestfinished", again), (21, "request", last),
                                   (300, "requestfinished", last)], 100 * MB)
        self.assertIsNone(code, said)
        self.assertGreaterEqual(took, 300)

    def test_an_upload_that_never_ends_stops_at_the_cap(self):
        code, took, said = submit(upload(4000 * MB, 1000, 20), 4000 * MB)
        self.assert_unconfirmed(code, said)
        self.assertAlmostEqual(took, C.UPLOAD_CAP, delta=5)

    def test_the_biggest_film_fits_under_the_cap_at_the_floor_speed(self):
        self.assertGreaterEqual(C.UPLOAD_CAP * C.UPLOAD_FLOOR, 2.96e9)

    def test_a_small_video_that_starts_late_is_not_left_behind(self):
        # The old wait gave up 20 s after Post when no upload had started yet.
        code, took, said = submit(upload(1 * MB, 1, 3, start=40), 1 * MB)
        self.assertIsNone(code, said)
        self.assertGreaterEqual(took, 43)

    def test_a_small_video_and_a_hanging_poll(self):
        poll = Request("https://www.linkedin.com/realtime/uploadStatus", 100, method="POST")
        code, took, said = submit(upload(1 * MB, 1, 3) + [(2, "request", poll)], 1 * MB)
        self.assertIsNone(code, said)
        self.assertIn("set aside as a long poll", said)
        self.assertLess(took, 170)

    def test_a_post_with_no_video_still_ends(self):
        code, took, said = submit([], 0)
        self.assertIsNone(code, said)
        self.assertLess(took, 60)


if __name__ == "__main__":
    unittest.main()
