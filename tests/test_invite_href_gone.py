# -*- coding: utf-8 -*-
"""devthrottle#4967: the invite control's href stopped being the invitation page.

Since 2026-12-09 the top card's Connect <a> has href https://www.linkedin.com/
(on some profiles the profile's own URL) and still the label "Invite <name> to
connect". `connect` read the invitation page off that href, so every invitation
was refused. Measured 2026-12-10: the custom-invite page, loaded for the
profile's slug, still renders the same modal naming the same person.

The controls below are the measured shapes, with the person replaced. Every test
that expects a "go" failed on main (the href was handed through and the
pre-check refused it); every test that expects a refusal must keep refusing:
the identity proof is not weakened to get a send through.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cc_linkedin_kit import connections as N
from cc_linkedin_kit import people as P

NAME = "Jane Example"
SLUG = "jane-example"
PAGE = "https://www.linkedin.com/in/jane-example/"
ARIA = "Invite Jane Example to connect"
HOME = {"text": "Connect", "aria": ARIA, "href": "https://www.linkedin.com/", "disabled": False}
SELF_LINK = dict(HOME, href=PAGE)


def through(item, name=NAME, page=PAGE, slug=SLUG, via="topcard"):
    """read-profile's answer for this control, then connect's pre-check on it.

    The control goes through _invite first, as it does in _connect: a control
    _invite does not recognise never reaches _decide, and the refusal is then
    connect's "no invite control"."""
    found = P._invite([{"text": "Message", "aria": "", "href": "", "disabled": False}, item])
    if found is None:
        return None, N.decide_precheck("2nd", False, "no invite control", False, None, None,
                                       slug)
    can, reason, via, url = P._decide(found, "on the top card", via, name, page)
    return url, N.decide_precheck("2nd", can, reason, False, via, url, slug)


class TheCardsHrefIsNoLongerThePage(unittest.TestCase):

    def test_home_page_href_with_this_persons_label_goes(self):
        url, decided = through(HOME)
        self.assertEqual(decided, ("go", None))
        self.assertEqual(url, "https://www.linkedin.com/preload/custom-invite/?vanityName="
                              "jane-example")

    def test_profile_href_with_this_persons_label_goes(self):
        self.assertEqual(through(SELF_LINK)[1], ("go", None))

    def test_a_doubled_space_in_the_label_is_normalised(self):
        self.assertEqual(through(dict(HOME, aria="Invite  Jane Example to connect"))[1],
                         ("go", None))

    def test_a_label_broken_over_lines_is_not_an_invite_control(self):
        # INVITE_ARIA's .+ does not cross a newline, so _invite never hands this
        # to _decide. It refuses; it is not normalised into a go.
        with self.assertRaises(N.Refused):
            through(dict(HOME, aria="Invite Jane\nExample to connect"))

    def test_a_percent_encoded_slug_is_built_as_the_profile_spells_it(self):
        # The invitation page and the pre-check only. The connect verb's own
        # landing check refuses an encoded slug before this is reached - that is
        # devthrottle#4936, separate, and not claimed fixed here.
        page = "https://www.linkedin.com/in/j%C3%B6rg-x/"
        url, decided = through(dict(HOME, aria="Invite Jörg X to connect"),
                               name="Jörg X", page=page, slug="jörg-x")
        self.assertEqual(decided, ("go", None))
        self.assertTrue(url.endswith("vanityName=j%C3%B6rg-x"), url)


class TheIdentityProofIsNotWeakened(unittest.TestCase):

    def test_a_label_naming_someone_else_refuses(self):
        url = P._decide(dict(HOME, aria="Invite Someone Else to connect"),
                        "on the top card", "topcard", NAME, PAGE)[3]
        self.assertIsNone(url)
        with self.assertRaises(N.Refused):
            through(dict(HOME, aria="Invite Someone Else to connect"))

    def test_no_label_refuses(self):
        # The More menu's item had no aria-label when it was measured.
        with self.assertRaises(N.Refused):
            through(dict(HOME, aria=""), via="more-menu")

    def test_a_label_that_only_contains_the_name_refuses(self):
        with self.assertRaises(N.Refused):
            through(dict(HOME, aria="Invite Jane Example Smith to connect"))

    def test_a_page_that_is_not_a_profile_refuses(self):
        with self.assertRaises(N.Refused):
            through(HOME, page="https://www.linkedin.com/feed/")

    def test_the_page_is_built_for_the_profile_loaded_and_checked_against_the_one_asked(self):
        # A profile that redirected to another slug is refused by connect before
        # this; even so, the built page is for the slug the page shows, and the
        # pre-check holds it against the slug asked for.
        with self.assertRaises(N.Refused):
            through(HOME, page="https://www.linkedin.com/in/someone-else/")

    def test_a_custom_invite_href_for_someone_else_still_refuses(self):
        stranger = dict(HOME, href="/preload/custom-invite/?vanityName=someone-else")
        with self.assertRaises(N.Refused):
            through(stranger)

    def test_the_refusal_says_why(self):
        with self.assertRaises(N.Refused) as cm:
            through(dict(HOME, aria="Invite Someone Else to connect"))
        self.assertIn("cannot be proven", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
