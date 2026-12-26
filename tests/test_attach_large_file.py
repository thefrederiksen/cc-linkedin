# -*- coding: utf-8 -*-
"""A video of 50 MB or more could not be attached (the Reposter's u8y6oLTYU7E
and zpWCmOnOzrs, 25 and 29 Nov 2026).

THE DEFECT. Playwright takes a browser attached over CDP to be on another
machine unless it is told is_local, so set_input_files sent the file's CONTENT
and refused: "Cannot transfer files larger than 50Mb to a browser not
co-located with the server".

The fake browser below refuses as Playwright does. No browser is opened here.
"""
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.sync_api import Error as PWError

from cc_linkedin_kit import browser as B

LIMIT = 50 * 1024 * 1024


class FakeBrowser(object):
    def __init__(self, is_local):
        self.is_local = is_local

    def set_input_files(self, path):
        if not self.is_local and os.path.getsize(path) >= LIMIT:
            raise PWError("Cannot transfer files larger than 50Mb to a browser not co-located with the server")
        return path


class FakeChromium(object):
    def connect_over_cdp(self, url, timeout=None, is_local=None):
        return FakeBrowser(is_local)


class AttachLargeFile(unittest.TestCase):
    def test_the_attached_browser_takes_a_file_of_50_mb(self):
        with tempfile.TemporaryDirectory() as folder:
            film = os.path.join(folder, "film.mp4")
            with open(film, "wb") as f:
                f.truncate(LIMIT)           # sparse: the size without the disk
            with mock.patch.object(B, "TargetHidingProxy"):
                browser, _ = B.attach_cdp(types.SimpleNamespace(chromium=FakeChromium()), 9224)
            self.assertEqual(browser.set_input_files(film), film)


if __name__ == "__main__":
    unittest.main()
