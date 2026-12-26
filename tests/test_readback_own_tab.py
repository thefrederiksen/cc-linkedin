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


# ---------------------------------------------------------------- review 6404354526

class OrderedTab(FakeTab):
    """A FakeTab that writes its close into a shared journal."""

    def __init__(self, name, journal):
        FakeTab.__init__(self, name)
        self.journal = journal

    def close(self):
        self.journal.append("close " + self.name)
        FakeTab.close(self)


class ReopenOrder(unittest.TestCase):
    """Finding 2. The posting tab is in a window of its own; if it is Chrome's
    last window, closing it first can end the browser before the fresh tab
    exists. So the fresh tab opens first."""

    def test_the_fresh_tab_opens_before_the_posting_tab_closes(self):
        journal = []
        posting, fresh = OrderedTab("posting", journal), OrderedTab("fresh", journal)

        def opener(browser):
            journal.append("open fresh")
            return fresh

        real = C.open_working_tab
        C.open_working_tab = opener
        try:
            lp = bare_page(posting)
            with contextlib.redirect_stdout(io.StringIO()):
                lp.reopen_for_readback()
        finally:
            C.open_working_tab = real
        self.assertEqual(journal, ["open fresh", "close posting"])
        self.assertIs(lp.page, fresh)


def run_cmd_post(lp, shot=None):
    """cmd_post against a fake LP; returns (exit code or None, stdout)."""

    class FakeBrowser(object):
        def close(self):
            pass

    @contextlib.contextmanager
    def fake_playwright():
        yield object()

    saved = (C.sync_playwright, C.attach_page, C.close_file_dialogs)
    C.sync_playwright = fake_playwright
    C.attach_page = lambda p, a, s: (FakeBrowser(), lp)
    C.close_file_dialogs = lambda what, port: False
    fd, name = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("How to Run AI Agents Safely (How We Work 16)\n")
    out = io.StringIO()
    code = None
    try:
        a = type("A", (), dict(media=[], text=name, schedule=None, submit=True, shot=shot, port=9224))()
        with no_sleep(), contextlib.redirect_stdout(out):
            try:
                C.cmd_post(a)
            except SystemExit as stop:
                code = stop.code
    finally:
        C.sync_playwright, C.attach_page, C.close_file_dialogs = saved
        os.unlink(name)
    return code, out.getvalue()


class ScriptedLP(object):
    """The LinkedIn page as cmd_post sees it. `raise_in` names the one step
    that raises a plain playwright Error (not a timeout)."""
    admin = ADMIN
    choosers = 0
    clicked = None

    def __init__(self, raise_in=None, error="Execution context was destroyed, most likely because of a navigation"):
        self.page = self
        self.raise_in = raise_in
        self.error = error
        self.calls = []

    def _step(self, name):
        self.calls.append(name)
        if self.raise_in == name:
            raise PWError(self.error)

    def ensure_empty_composer(self):
        self._step("composer")

    def evaluate(self, script, arg=None):
        return ""

    def type_text(self, text):
        self._step("text")

    def submit(self, label, first):
        self._step("before click")
        self.clicked = label
        self._step("after click")

    def reopen_for_readback(self):
        self._step("reopen")

    def find_post(self, url, first, minutes):
        self._step("find_post")
        return "urn:li:activity:1"

    def screenshot(self, path):
        self._step("screenshot")

    def composer_open(self):
        return False

    def live_dialog(self):
        return type("D", (), dict(count=lambda self: 0))()

    def close(self):
        self.calls.append("close")


class AnyErrorAfterPostIsOneFail(unittest.TestCase):
    """Finding 1. Only the read-back's goto was guarded. The evaluate after it
    and the screenshot can raise "Execution context was destroyed", a plain
    playwright Error, and cmd_post caught only timeouts: a traceback, exit 1,
    no FAIL line. Once Post is clicked, any playwright Error is one FAIL that
    says the post was clicked, with no retry."""

    def assert_one_fail(self, code, said, lp):
        self.assertEqual(code, 1, said)
        fails = [l for l in said.splitlines() if l.startswith("FAIL ")]
        self.assertEqual(len(fails), 1, said)
        self.assertTrue(fails[0].startswith("FAIL Post was clicked"), fails[0])
        self.assertIn("Execution context was destroyed", fails[0])
        self.assertEqual(lp.calls.count("find_post"), 1 if "find_post" in lp.calls else 0, "never a retry")
        self.assertEqual(lp.calls[-1], "close", "the tab is still closed on the way out")

    def test_an_error_in_the_readback_evaluate_is_a_named_fail(self):
        lp = ScriptedLP(raise_in="find_post")
        code, said = run_cmd_post(lp)
        self.assert_one_fail(code, said, lp)
        self.assertNotIn("RESULT posted", said)

    def test_an_error_opening_the_fresh_tab_is_a_named_fail(self):
        lp = ScriptedLP(raise_in="reopen")
        code, said = run_cmd_post(lp)
        self.assert_one_fail(code, said, lp)

    def test_an_error_in_the_upload_wait_after_the_click_is_a_named_fail(self):
        lp = ScriptedLP(raise_in="after click")
        code, said = run_cmd_post(lp)
        self.assert_one_fail(code, said, lp)

    def test_an_error_in_the_last_screenshot_is_a_named_fail(self):
        lp = ScriptedLP(raise_in="screenshot")
        code, said = run_cmd_post(lp, shot="x.png")
        self.assert_one_fail(code, said, lp)
        self.assertIn("urn:li:activity:1 is on the page", said, "a post already found is named as found")

    def test_an_error_before_the_click_is_not_called_a_post(self):
        lp = ScriptedLP(raise_in="before click")
        with self.assertRaises(PWError):
            run_cmd_post(lp)


class FakeClock(object):
    """Stands in for the time module inside cc_linkedin: sleep advances it."""

    def __init__(self):
        self.now = 1000.0
        self.ticks = []

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += s
        for fn in list(self.ticks):
            fn(self.now)

    def strftime(self, fmt):
        return "00:00:00"


class Req(object):
    def __init__(self, method, url):
        self.method, self.url = method, url

    def all_headers(self):
        return {}

    def response(self):
        return type("Response", (), dict(status=201))()


class SubmitTab(object):
    """The posting tab, as submit drives it: one Post button, a composer that
    detaches at once, and request events the test fires."""

    def __init__(self, on_click, clock=None):
        self.handlers = {}
        self.on_click = on_click
        self.clock = clock
        self.main_frame = object()

    def on(self, event, fn):
        self.handlers.setdefault(event, []).append(fn)

    def fire(self, event, arg):
        for fn in self.handlers.get(event, []):
            fn(arg)

    def locator(self, sel):
        tab = self

        class Btn(object):
            first = None

            def count(self):
                return 1

            def click(self, timeout=None):
                tab.on_click()

        b = Btn()
        b.first = b
        return type("L", (), dict(get_by_role=lambda self, *a, **k: b))()

    def wait_for_selector(self, sel, **kw):
        pass

    def wait_for_timeout(self, ms):
        self.clock.sleep(ms / 1000.0)


def run_submit(script):
    """Run Page.submit("Post") on a fake clock. `script(tab, clock)` sets up
    the requests. Returns the log."""
    clock = FakeClock()
    holder = {}
    tab = SubmitTab(lambda: script(holder["tab"], clock), clock)
    holder["tab"] = tab
    lp = bare_page(tab)
    real = C.time
    C.time = clock
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            lp.submit("Post", "x")
    finally:
        C.time = real
    return out.getvalue(), clock


UPLOAD = "https://www.linkedin.com/dms-uploads/sp/v2/D4E05AQ/chunk-7"


class SubmitWaitSaysWhatItSaw(unittest.TestCase):
    """Finding 3. At the 600 s cap the wait logged "upload traffic finished"
    while uploads were live, and a request pending over 120 s was dropped
    without a word. Nothing retries: the log names what is still pending
    instead of claiming it finished. These are posts with no video, or what is
    left once the video is up; the video itself is in test_upload_wait.py."""

    def test_an_upload_that_finishes_is_still_reported_finished(self):
        def script(tab, clock):
            r = Req("PUT", UPLOAD)
            tab.fire("request", r)
            clock.ticks.append(lambda now: tab.fire("requestfinished", r) if now > 1030 else None)
        said, clock = run_submit(script)
        self.assertIn("upload traffic finished", said)
        self.assertLess(clock.now - 1000, 600)

    def test_uploads_live_at_the_cap_are_named_and_not_called_finished(self):
        def script(tab, clock):
            # a new chunk every 60 s, none of them ever finishing
            state = {"next": 0}

            def chunk(now):
                if now - 1000 >= state["next"]:
                    tab.fire("request", Req("PUT", UPLOAD + "?n=%d" % state["next"]))
                    state["next"] += 60
            clock.ticks.append(chunk)
            chunk(clock.now)
        said, clock = run_submit(script)
        self.assertNotIn("upload traffic finished", said)
        self.assertIn("NOT finished", said)
        self.assertIn(UPLOAD, said)
        self.assertLessEqual(clock.now - 1000, 602, "no extra waiting past the cap")

    def test_a_request_set_aside_after_120s_is_named(self):
        def script(tab, clock):
            tab.fire("request", Req("POST", "https://www.linkedin.com/voyager/api/upload/longpoll"))
        said, clock = run_submit(script)
        self.assertIn("set aside", said)
        self.assertIn("voyager/api/upload/longpoll", said)
        self.assertNotIn("upload traffic finished", said, "a pending request is never called finished")


class OwnNavigationsAreNewDocumentsOnly(unittest.TestCase):
    """Nit. framenavigated also fires for the SPA's own history navigations.
    The log names only a new document loading in the posting tab."""

    def test_only_a_new_document_is_logged(self):
        tab = SubmitTab(lambda: None)
        tab.url = "https://www.linkedin.com/notifications/"
        lp = bare_page(tab)
        lp.watch_own_navigations()
        self.assertNotIn("framenavigated", tab.handlers)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            tab.fire("domcontentloaded", tab)
        self.assertIn("loaded a new document by itself: https://www.linkedin.com/notifications/", out.getvalue())


if __name__ == "__main__":
    unittest.main()
