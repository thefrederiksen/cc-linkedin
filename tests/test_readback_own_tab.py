# -*- coding: utf-8 -*-
"""The Reposter's LinkedIn posts of 2026-12-10 (M1fThTiqKYY) and 2026-12-11
(gnvYg-_8tq8): both went out, and both were recorded unconfirmed.

THE DEFECT. After Post and the upload wait, `find_post` navigated the POSTING
tab back to the published list. Both days Playwright raised

    Page.goto: Navigation to ".../admin/page-posts/published/" is interrupted
    by another navigation to "https://www.linkedin.com/notifications/?..."

(on 10 Dec to /mynetwork). That is a plain playwright Error, not a
TimeoutError. find_post caught nothing and cmd_post catches only timeouts, so
the run ended in a traceback with exit 1 and no FAIL line.

THE FIX. The read-back runs in a fresh working tab (the posting tab is closed
once its upload traffic has finished), and a navigation error in the read-back
is a FAIL that names it. No retry: one error, one FAIL.

No browser is opened here. The pages are fakes that behave as the live one did.
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cc_linkedin as C
from playwright.sync_api import Error as PWError, TimeoutError as PWTimeout

ADMIN = "https://www.linkedin.com/company/%s/admin/page-posts/published/" % "our-page"
# The exception text of 2026-12-11 14:03:40, as runs.log kept it.
INTERRUPTED = ('Page.goto: Navigation to "%s" is interrupted by another navigation to '
               '"https://www.linkedin.com/notifications/?%%27%%27=true&skipRedirect=false&lipi=urn%%3Ali'
               '%%3Apage%%3Ad_flagship3_company_admin"' % ADMIN)


class FakeTab(object):
    def __init__(self, name, goto_error=None, card=None):
        self.name = name
        self.goto_error = goto_error
        self.card = card
        self.gotos = []
        self.closed = False
        self.handlers = {}

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    def goto(self, url, **kw):
        self.gotos.append(url)
        if self.goto_error is not None:
            raise self.goto_error

    def evaluate(self, script, arg=None):
        return self.card

    def close(self):
        self.closed = True


def bare_page(tab):
    """A Page without its constructor (which would open a real tab)."""
    lp = C.Page.__new__(C.Page)
    lp.page = tab
    lp.browser = object()
    lp.admin = ADMIN
    lp.choosers = 0
    return lp


@contextlib.contextmanager
def no_sleep():
    real = C.time.sleep
    C.time.sleep = lambda s: None
    try:
        yield
    finally:
        C.time.sleep = real


class FindPost(unittest.TestCase):
    def test_interrupted_navigation_is_a_named_fail_not_a_traceback(self):
        tab = FakeTab("readback", goto_error=PWError(INTERRUPTED))
        out = io.StringIO()
        with no_sleep(), contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as stop:
            bare_page(tab).find_post(ADMIN, "How to Run AI Agents Safely", 5)
        self.assertEqual(stop.exception.code, 1)
        said = out.getvalue()
        self.assertTrue(said.startswith("FAIL Post was clicked"), said)
        self.assertIn("interrupted by another navigation", said)
        self.assertEqual(len(tab.gotos), 1, "one error is one FAIL, never a retry")

    def test_a_timeout_still_reaches_the_runs_own_timeout_handling(self):
        tab = FakeTab("readback", goto_error=PWTimeout("Timeout 60000ms exceeded."))
        with no_sleep(), self.assertRaises(PWTimeout):
            bare_page(tab).find_post(ADMIN, "x", 5)

    def test_the_card_found_is_returned(self):
        tab = FakeTab("readback", card="urn:li:activity:1")
        with no_sleep():
            self.assertEqual(bare_page(tab).find_post(ADMIN, "x", 5), "urn:li:activity:1")


class ReopenForReadback(unittest.TestCase):
    def test_the_posting_tab_is_closed_and_a_fresh_one_reads_back(self):
        posting, fresh = FakeTab("posting"), FakeTab("fresh")
        real = C.open_working_tab
        C.open_working_tab = lambda browser: fresh
        try:
            lp = bare_page(posting)
            with contextlib.redirect_stdout(io.StringIO()):
                lp.reopen_for_readback()
        finally:
            C.open_working_tab = real
        self.assertTrue(posting.closed)
        self.assertIs(lp.page, fresh)
        self.assertIn("filechooser", fresh.handlers, "the fresh tab keeps the OS file dialog out too")
        self.assertEqual(posting.gotos, [], "the posting tab is never navigated")


class CmdPostOrder(unittest.TestCase):
    """cmd_post itself: Post, then the fresh tab, then the read-back."""

    def test_readback_happens_after_reopen(self):
        calls = []

        class FakeLP(object):
            admin = ADMIN
            choosers = 0

            def __init__(self):
                self.page = self

            def ensure_empty_composer(self):
                calls.append("composer")

            def evaluate(self, script, arg=None):
                return ""

            def type_text(self, text):
                calls.append("text")

            def submit(self, label, first):
                calls.append("submit " + label)

            def reopen_for_readback(self):
                calls.append("reopen")

            def find_post(self, url, first, minutes):
                calls.append("find_post")
                return "urn:li:activity:1"

            def close(self):
                calls.append("close")

        class FakeBrowser(object):
            def close(self):
                pass

        @contextlib.contextmanager
        def fake_playwright():
            yield object()

        saved = (C.sync_playwright, C.attach_page, C.close_file_dialogs)
        C.sync_playwright = fake_playwright
        C.attach_page = lambda p, a, shot: (FakeBrowser(), FakeLP())
        C.close_file_dialogs = lambda what, port: False
        text = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8")
        text.write("How to Run AI Agents Safely (How We Work 16)\n")
        text.close()
        try:
            a = type("A", (), dict(media=[], text=text.name, schedule=None, submit=True, shot=None, port=9224))()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                C.cmd_post(a)
        finally:
            C.sync_playwright, C.attach_page, C.close_file_dialogs = saved
            os.unlink(text.name)
        self.assertEqual(calls, ["composer", "text", "submit Post", "reopen", "find_post", "close"])
        self.assertIn("RESULT posted", out.getvalue())


if __name__ == "__main__":
    unittest.main()
