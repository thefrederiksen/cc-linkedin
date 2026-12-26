# -*- coding: utf-8 -*-
"""A video over 50 MB could not be attached (the Reposter's u8y6oLTYU7E and
zpWCmOnOzrs, 25 and 29 Nov 2026).

THE DEFECT. Playwright attached over CDP takes the browser to be on another
machine, so set_input_files sends the file's CONTENT, and refuses more than
50 MB: "Cannot transfer files larger than 50Mb to a browser not co-located with
the server". Our Chrome is always on this machine, so it is given the PATH.

The fake page refuses exactly as Playwright does. No browser is opened here.
"""
import contextlib
import io
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import cc_linkedin as C

LIMIT = 50 * 1024 * 1024


class Session(object):
    def __init__(self, page):
        self.page = page
        self.detached = False

    def send(self, method, params=None):
        self.page.sent.append((method, params))
        if method == "Runtime.evaluate":
            if not self.page.has_input:
                return {"result": {"type": "object", "subtype": "null", "value": None}}
            return {"result": {"type": "object", "objectId": "input-1"}}
        if method == "DOM.setFileInputFiles" and self.page.broken:
            raise C.PWError("Protocol error (DOM.setFileInputFiles): Not allowed")
        return {}

    def detach(self):
        self.detached = True


class Locator(object):
    """Any control of the media editor: it is there, and pressing it works."""

    first = property(lambda self: self)

    def click(self, timeout=None):
        pass

    wait_for = click

    def get_by_role(self, *a, **k):
        return self

    def set_input_files(self, files):
        if sum(os.path.getsize(f) for f in files) > LIMIT:
            raise C.PWError("Cannot transfer files larger than 50Mb to a browser not co-located with the server")


class FakePage(object):
    def __init__(self, has_input=True, broken=False):
        self.has_input, self.broken = has_input, broken
        self.sent, self.sessions = [], []
        self.context = self

    def new_cdp_session(self, page):
        assert page is self
        self.sessions.append(Session(self))
        return self.sessions[-1]

    def locator(self, selector):
        return Locator()

    def wait_for_selector(self, selector, **k):
        pass

    def evaluate(self, script, arg=None):
        return [{"id": "media-editor-file-selector__file-input", "accept": "image/png,video/mp4", "editor": True}]


def attach(page, files):
    lp = C.Page.__new__(C.Page)         # no browser: attach() only needs the page
    lp.page = page
    with contextlib.redirect_stdout(io.StringIO()):
        return lp.attach(files)


class AttachLargeFile(unittest.TestCase):
    def file(self, name, size):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, name)
        with open(path, "wb") as f:
            f.truncate(size)            # sparse: the size without the disk
        return path

    def paths_given(self, page):
        return [p["files"] for m, p in page.sent if m == "DOM.setFileInputFiles"]

    def test_a_video_over_50_mb_is_given_to_chrome_as_a_path(self):
        page, film = FakePage(), self.file("film.mp4", LIMIT + 1)
        self.assertTrue(attach(page, [film]))
        self.assertEqual(self.paths_given(page), [[film]])
        self.assertEqual(page.sent[-1][1]["objectId"], "input-1")
        self.assertIn(C.FILE_INPUT, page.sent[0][1]["expression"])

    def test_small_files_go_the_same_one_way(self):
        page = FakePage()
        images = [self.file("a.png", 10), self.file("b.png", 10)]
        self.assertFalse(attach(page, images))
        self.assertEqual(self.paths_given(page), [images])

    def test_the_session_is_let_go_even_when_chrome_says_no(self):
        page = FakePage(broken=True)
        with self.assertRaisesRegex(C.PWError, "Not allowed"):
            attach(page, [self.file("film.mp4", 10)])
        self.assertTrue(page.sessions[0].detached)

    def test_an_input_that_went_away_is_one_fail(self):
        page, out = FakePage(has_input=False), io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            C.give_files(page, C.FILE_INPUT, ["x.mp4"])
        self.assertIn("FAIL", out.getvalue())
        self.assertEqual(self.paths_given(page), [])


if __name__ == "__main__":
    unittest.main()
