# -*- coding: utf-8 -*-
r"""cc-linkedin: post to a LinkedIn Page through your own signed-in browser.

    cc-linkedin post      --page ID --page-name NAME --text FILE [--media FILE ...]
                          [--schedule "YYYY-MM-DD HH:MM"] [--submit] [--shot PNG] [--port N]
    cc-linkedin scheduled  --page ID --page-name NAME [--port N]
    cc-linkedin unschedule --page ID --page-name NAME --match "opening words" [--port N]

It drives a Chrome that is ALREADY RUNNING and ALREADY SIGNED IN, over its remote
debugging port, using Playwright as a library. No new browser, no login, no API.
The flow is the human flow: open the composer, attach the file, type the text,
press Post (or pick a date and time and press Schedule).

Every step is followed by a PRESENCE check that names what it expects to see.
A missing thing is a failed run, never a skipped step. Without --submit the post
is staged, screenshotted and then DISCARDED, and that is the recommended first
run for any new text or media: it exercises everything except the final press.

Output contract (for callers):
    RESULT staged file=... shot=... seconds=N
    RESULT posted file=... urn=urn:li:activity:N url=... seconds=N
    RESULT scheduled file=... when="..." seconds=N
    RESULT already-posted file=...
    FAIL <reason>            exit 1, composer discarded, tab closed, nothing left

MEASURED ON THE LIVE PAGE, 2026-09-09 (every rule below was watched failing first)
  * `?share=true` on the page-posts admin URL opens the composer directly, as the
    Page. Identity is still checked: the dialog must name the page.
  * "Add media" opens an in-page Editor with exactly ONE file input
    (id media-editor-file-selector__file-input). The file is set on that input.
    "Upload from computer" is NEVER clicked: it opens a native OS dialog that no
    browser automation can close.
  * Media FIRST, text second. Leaving the media editor remounts the text editor.
  * Text goes in as insertText runs with one Enter per newline. One insertText
    with newlines inside multiplies them.
  * A Page keeps ONE server-side draft per admin and offers it back into the
    next composer. A composer that opens non-empty is discarded and reopened
    once; twice means something is wrong and the run stops.
  * THE VIDEO IS UPLOADED AFTER THE POST CLICK, from inside the page. Navigating
    away kills it and nothing is posted. The published list does not update
    live either. So: wait for the upload traffic to finish, THEN reload.
  * Dismiss and Discard are pressed with the KEYBOARD (focus + Enter). The
    prompt's Discard button sits exactly over the admin page's Photo button; a
    mouse click that lands after the prompt is gone opens Photo's native file
    chooser. A keystroke cannot fall through.
  * Some videos leave inert role=dialog shells behind (the player's modal). A
    live dialog is one holding a Dismiss, Discard, Post or Schedule button.
  * devthrottle#4901: the working tab INTERCEPTS file choosers over CDP, so no
    click of ours can put a native "Open" dialog on screen, and a run killed
    mid-upload can no longer leave one behind to stop every unattended seat
    after it. A dialog the Chrome we drive owns, found while we hold its lock,
    is an orphan and is cancelled; one owned by any other program still
    refuses the run.

MEASURED ON THE LIVE PAGE, 2026-11-11 (a refused post, reproduced by staging)
  * "Add media" now opens the native Open dialog together with the media
    editor. Every Page session listens for file choosers, so Playwright takes
    them and Windows never shows one; the file still goes in by the editor's
    own input.
  * Open chat bubbles in the messaging overlay carry file inputs of their own.
    Only the inputs inside the media editor's modal are counted.
  * Dismiss in the media editor goes back to the composer; it does not close
    it. Discard presses Dismiss again until nothing is left, at most three
    rounds.
  * The working tab is created in a NEW WINDOW, without activating it, so the
    person using the browser is not interrupted and the tab's renderer is not
    starved at idle priority (devthrottle#4340). The final screenshot brings it
    to the front.

MEASURED IN THE REPOSTER'S RUNS, 2026-12-10 AND 2026-12-11 (two posts out, both unconfirmed)
  * After Post and two minutes of upload, the read-back's goto in the posting
    tab raised Playwright's "Navigation ... is interrupted by another
    navigation" to a top-nav link (/mynetwork, then /notifications). It was
    not a timeout, so nothing caught it: a traceback, exit 1, no FAIL line.
    The read-back on its own, in a tab that has posted nothing, loads cleanly
    (three rounds of goto, 2026-12-17, no main-frame navigation but ours).
  * So the read-back runs in a FRESH working tab, opened once the upload
    traffic has finished; the posting tab is closed. Any navigation error in
    the read-back is a FAIL naming it. The posting tab logs every main-frame
    navigation it makes after Post, so the next one is named in the run.
"""
import argparse
import datetime
import os
import re
import sys
import time

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout, Error as PWError

from cc_linkedin_kit.browser import (AttachError, BrowserLock, Pace, attach_cdp,
                                     attach_error_text, cancel_orphan_dialogs, close_file_dialogs,
                                     open_working_tab, set_view_purpose)

VIDEO_EXT = (".mp4", ".mov", ".webm", ".avi", ".m4v", ".mpeg", ".mpg", ".wmv", ".flv")
IMAGE_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")
FILE_INPUT = "input#media-editor-file-selector__file-input"

# The wait for a video's upload (Page.submit). LinkedIn uploads after the click.
UPLOAD_CAP = 2700           # the longest it may take: the biggest film made so far, 3.0 GB, at UPLOAD_FLOOR
UPLOAD_FLOOR = 1.1e6        # bytes a second (9 Mbit/s): the slowest line that cap allows for 3 GB
UPLOAD_STALL = 300          # no progress for this long, plus one request's own time, is a stall
UPLOAD_QUIET = 30           # after the last byte: LinkedIn's own closing requests
UPLOAD_BODY = 256 * 1024    # a request this big is an upload whatever its address
LIVE_BUTTON = re.compile(r"^(Dismiss|Discard|Post|Schedule)$")


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def die(msg):
    print("FAIL " + msg, flush=True)
    sys.exit(1)


def needle(text):
    """The opening words of the text, used to find the post on the page afterwards."""
    return text.split("\n")[0].strip().strip('"')[:60]


# ---------------------------------------------------------------- page helpers

EDITOR_INPUTS = """(sel) => {
  // Every file input on the page, each marked with whether it sits in the same
  // modal as the media editor's own input. The page holds others: an open chat
  // bubble in the messaging overlay carries two (attachment-input-emberNNN).
  const own = document.querySelector(sel);
  const modal = own ? (own.closest('[role=dialog]') || own.closest('.artdeco-modal')) : null;
  const walk = (root, acc) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.tagName === 'INPUT' && el.type === 'file')
        acc.push({id: el.id, accept: el.accept, editor: !!modal && modal.contains(el)});
      if (el.shadowRoot) walk(el.shadowRoot, acc);
    }
    return acc;
  };
  return walk(document, []);
}"""


def body_bytes(request):
    """How many bytes a finished request sent, by its own Content-Length. (Not
    request.sizes(): that says 0 for a file, measured 25 Dec 2026.)"""
    size = request.all_headers().get("content-length") or "0"
    return int(size) if size.isdigit() else 0


def editor_inputs(found):
    """The file inputs that belong to the media editor, out of every file input
    on the page (EDITOR_INPUTS). Anything outside the editor's modal is not
    ours: on 2026-11-11 four open chat bubbles in the messaging overlay put
    eight more inputs on the admin page, and counting the whole page refused a
    post that was fine."""
    return [i for i in found if i.get("editor")]


EDITOR_TEXT = """() => {
  const ed = document.querySelector('.share-creation-state .ql-editor');
  if (!ed) return null;
  return [...ed.querySelectorAll('p')].map(p => p.textContent).join(String.fromCharCode(10));
}"""

DIALOG_TEXT = "() => { const d = document.querySelector('[role=dialog]'); return d ? d.innerText : null; }"

FIND_CARD = """(first) => {
  for (const card of document.querySelectorAll('[data-urn], [data-id]')) {
    if ((card.innerText || '').includes(first))
      return card.getAttribute('data-urn') || card.getAttribute('data-id');
  }
  return null;
}"""


class Page(object):
    """One LinkedIn Page admin, driven through one working tab."""

    # The label of the button submit() pressed ("Post" or "Schedule"), set the
    # moment it is clicked. From then on cmd_post reads any playwright Error as
    # "clicked, outcome unknown", never as a crash.
    clicked = None

    # The size of the video attach() put in the composer, 0 without one.
    video_bytes = 0

    def __init__(self, browser, page_id, page_name, shot, port):
        self.port = port
        self.browser = browser
        self.page_id = page_id
        self.page_name = page_name
        self.shot = shot
        self.admin = "https://www.linkedin.com/company/%s/admin/page-posts/published/" % page_id
        # The same tab every verb opens: its own window, never activated. A
        # hidden background tab starves on a busy machine (devthrottle#4340).
        self.page = open_working_tab(browser)
        # Any file chooser the page opens is taken by Playwright, so Windows
        # never shows one. Measured 2026-11-11: pressing "Add media" now opens
        # the media editor AND the native Open dialog at once, and that dialog
        # was left stranded on the screen. The file still goes in through the
        # editor's own input (attach); this listener only keeps the OS out.
        self.choosers = 0
        self.page.on("filechooser", self._chooser)

    def _chooser(self, chooser):
        self.choosers += 1
        log("file chooser intercepted (%d); no native dialog shown" % self.choosers)

    # -- state -------------------------------------------------------------

    def buttons(self):
        return self.page.evaluate("""() => [...document.querySelectorAll('[role=dialog] button')]
            .map(b => (b.getAttribute('aria-label') || b.innerText || '').trim()).filter(Boolean)""")

    def composer_open(self):
        return self.page.locator(".share-creation-state").count() > 0

    def live_dialog(self):
        return self.page.locator("[role=dialog]").filter(
            has=self.page.get_by_role("button", name=LIVE_BUTTON))

    def editor_text(self):
        return self.page.evaluate(EDITOR_TEXT) or ""

    def dialog(self):
        return self.page.locator("[role=dialog]")

    def has_button(self, name):
        return self.dialog().get_by_role("button", name=name, exact=True).count() > 0

    # -- composer ----------------------------------------------------------

    def open_composer(self):
        self.page.goto(self.admin + "?share=true", wait_until="domcontentloaded", timeout=60000)
        self.page.wait_for_selector(".share-creation-state .ql-editor", timeout=45000)
        time.sleep(2)
        header = self.page.evaluate(DIALOG_TEXT) or ""
        if self.page_name not in header:
            die("the composer does not name %r. It began: %r. Refusing to post as the wrong "
                "identity." % (self.page_name, header[:120]))
        log("composer open as %s" % self.page_name)

    def ensure_empty_composer(self):
        """Open the composer and prove it is empty, discarding one restored draft."""
        self.open_composer()
        for attempt in (1, 2):
            body = self.editor_text().strip()
            media = [b for b in ("Remove media", "Play") if self.has_button(b)]
            if not body and not media:
                log("composer is empty")
                return
            if attempt == 2:
                die("composer is still not empty after discarding the restored draft "
                    "(%d chars, media: %s)" % (len(body), media or "none"))
            log("composer restored a draft (%d chars, media: %s); discarding it" % (len(body), media or "none"))
            self.discard("restored draft")
            self.open_composer()

    def press(self, locator, what):
        """Activate a button with the keyboard. See the module header on why."""
        locator.focus()
        self.page.keyboard.press("Enter")
        log("%s pressed" % what)
        if close_file_dialogs(what, self.port):
            die("%s spawned a native file dialog" % what)

    DISMISS_ROUNDS = 3

    def dismiss_button(self):
        found = self.page.locator("[role=dialog] button[aria-label='Dismiss']")
        return found.first if found.count() else None

    def discard_prompt(self, timeout_ms):
        """The "Discard" choice of the save-as-draft prompt, or None if none comes."""
        choice = self.page.get_by_role("button", name="Discard", exact=True)
        try:
            choice.first.wait_for(state="visible", timeout=timeout_ms)
            return choice.first
        except PWTimeout:
            return None

    def closed(self, seconds):
        """True once neither the composer nor any live dialog is on the page."""
        deadline = time.time() + seconds
        while True:
            if not self.composer_open() and self.live_dialog().count() == 0:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.5)

    def start_box_back(self):
        try:
            self.page.get_by_role("button", name="Start a post").first.wait_for(state="visible", timeout=8000)
            return True
        except PWTimeout:
            return False

    def discard(self, why, fatal=True):
        """Dismiss the composer and choose Discard. Proven by the composer being
        gone and the page's own 'Start a post' box being back.

        Dismiss is pressed again while anything is left: Dismiss in the media
        editor only goes BACK to the composer (measured 2026-11-11), so a
        composer left in the media editor takes two. With fatal=False (clearing
        up after a failure that has already printed its FAIL) a failure here is
        logged, not a second FAIL line that would hide the cause."""
        log("discarding composer (%s)" % why)
        if self.closed(0):
            return True
        for _ in range(self.DISMISS_ROUNDS):
            had_content = bool(self.editor_text().strip()) or self.has_button("Remove media")
            dismiss = self.dismiss_button()
            if dismiss is None:
                # The composer may have finished closing just after the last
                # check gave up (it gets 4 s, and one with a video takes
                # longer). A page that is clean now is a discard, not a fault.
                if self.closed(4):
                    break
                return self.stop(fatal, "composer is open but has no Dismiss button; buttons=%s"
                                 % self.buttons()[:12])
            self.press(dismiss, "Dismiss")
            # An empty composer closes without a "save as draft?" prompt, so only a
            # composer with content is worth waiting on for one.
            choice = self.discard_prompt(8000 if had_content else 2500)
            if choice is not None:
                self.press(choice, "Discard")
            if self.closed(4):
                break
            log("still open after Dismiss; buttons=%s" % self.buttons()[:12])
        else:
            return self.stop(fatal, "composer still open after %d rounds of Dismiss + Discard; buttons=%s"
                             % (self.DISMISS_ROUNDS, self.buttons()[:12]))
        if not self.start_box_back():
            return self.stop(fatal, "the composer closed but the page's 'Start a post' box did not come back")
        log("composer discarded, nothing kept")
        return True

    def stop(self, fatal, msg):
        if fatal:
            die(msg)
        log("could not clear up: %s" % msg)
        return False

    # -- media -------------------------------------------------------------

    def attach(self, files):
        names = [os.path.basename(f) for f in files]
        is_video = names[0].lower().endswith(VIDEO_EXT)
        self.page.locator(".share-creation-state button[aria-label='Add media']").click(timeout=10000)
        self.page.wait_for_selector(FILE_INPUT, state="attached", timeout=20000)
        inputs = editor_inputs(self.page.evaluate(EDITOR_INPUTS, FILE_INPUT))
        if len(inputs) != 1:
            die("expected exactly one file input in the media editor, found %r" % inputs)
        accept = inputs[0]["accept"]
        for n in names:
            ext = os.path.splitext(n)[1].lower()
            if ext == ".mp4" and "video/mp4" not in accept:
                die("the file input does not accept video/mp4: %r" % accept)
            if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp") and "image/" not in accept:
                die("the file input does not accept images: %r" % accept)
        self.page.locator(FILE_INPUT).set_input_files(files)
        self.video_bytes = sum(os.path.getsize(f) for f in files if f.lower().endswith(VIDEO_EXT))
        log("file set: %s (%.1f MB)" % (", ".join(names), sum(os.path.getsize(f) for f in files) / 1048576.0))
        # proof the editor took THESE files: a control named after each, and Next enabled
        for n in names:
            self.page.wait_for_selector("[role=dialog] [aria-label*='%s']" % n.replace("'", "\\'"),
                                        timeout=180000)
        nxt = "[role=dialog] button:has-text('Next'):not([disabled])"
        self.page.wait_for_selector(nxt, timeout=60000)
        log("media editor shows %s, Next enabled" % ", ".join(names))
        self.page.locator(nxt).click(timeout=10000)
        self.page.wait_for_selector(".share-creation-state .ql-editor", timeout=45000)
        self.dialog().get_by_role("button", name="Remove media", exact=True).first.wait_for(timeout=60000)
        if is_video:
            self.dialog().get_by_role("button", name="Play", exact=True).first.wait_for(timeout=60000)
        log("media attached in composer (Remove media%s)" % (" + Play" if is_video else ""))
        return is_video

    def media_still_attached(self):
        return self.has_button("Remove media")

    # -- text --------------------------------------------------------------

    def type_text(self, text):
        editor = self.page.locator(".share-creation-state .ql-editor")
        editor.click(timeout=10000)
        for run in re.split(r"(\n+)", text):
            if not run:
                continue
            if run[0] == "\n":
                for _ in range(len(run)):
                    self.page.keyboard.press("Enter")
            else:
                self.page.keyboard.insert_text(run)
        time.sleep(1.5)
        got = self.editor_text().strip()
        if got != text:
            with open(self.shot + ".mismatch.txt", "w", encoding="utf-8") as f:
                f.write("WANT\n%s\n\nGOT\n%s\n" % (text, got))
            die("text in the composer does not match the file (%d vs %d chars); wrote %s.mismatch.txt"
                % (len(got), len(text), self.shot))
        log("text verified: %d chars, exact" % len(text))

    # -- schedule ----------------------------------------------------------

    def set_schedule(self, when):
        """Fill the Schedule dialog. `when` is a naive local datetime.

        Proven by reading both fields back and by the composer's primary button
        turning into 'Schedule'.
        """
        self.page.locator(".share-creation-state button[aria-label='Schedule post']").click(timeout=10000)
        date_box = self.page.locator("#share-post__scheduled-date")
        time_box = self.page.locator("#share-post__scheduled-time")
        date_box.wait_for(state="visible", timeout=15000)
        want_date = "%d/%d/%d" % (when.month, when.day, when.year)
        want_time = when.strftime("%I:%M %p").lstrip("0")
        # The date box is an artdeco datepicker: typed text is thrown away, the
        # calendar's own day buttons are the control. Their accessible names are
        # "Thursday, September 10, 2026." plus any state suffix.
        date_box.click()
        day_name = "%s, %s %d, %d." % (when.strftime("%A"), when.strftime("%B"), when.day, when.year)
        day = self.dialog().get_by_role("button", name=re.compile("^" + re.escape(day_name)))
        for _ in range(4):
            if day.count():
                break
            self.dialog().get_by_role("button", name="Next month", exact=True).first.click(timeout=10000)
            time.sleep(0.5)
        if day.count() != 1:
            die("calendar has no day named %r (is it more than three months out?)" % day_name)
        day.first.click(timeout=10000)
        time.sleep(0.5)
        time_box.click()
        self.page.keyboard.press("Control+A")
        self.page.keyboard.insert_text(want_time)
        self.page.keyboard.press("Tab")
        time.sleep(1)
        got_date, got_time = date_box.input_value(), time_box.input_value()
        if got_date != want_date or got_time != want_time:
            die("schedule fields read back %r %r, wanted %r %r" % (got_date, got_time, want_date, want_time))
        log("schedule set to %s %s" % (got_date, got_time))
        nxt = self.dialog().get_by_role("button", name="Next", exact=True)
        nxt.first.click(timeout=10000)
        try:
            self.page.locator(".share-creation-state").get_by_role(
                "button", name="Schedule", exact=True).wait_for(state="visible", timeout=15000)
        except PWTimeout:
            die("after Next the composer shows no Schedule button; buttons=%s" % self.buttons()[:14])
        log("composer primary button is now Schedule")

    # -- scheduled posts dialog ---------------------------------------------
    # Scheduled posts have no URL of their own. They are listed in a dialog
    # reached from an open composer: Schedule post -> "View all scheduled
    # posts". Each row is a preview button plus an "Actions menu for scheduled
    # post on <date>" button whose menu holds Post now / Modify schedule /
    # Edit post / Delete post.

    SCHED_ROWS = """() => {
      const NL = String.fromCharCode(10);
      const dlg = [...document.querySelectorAll('[role=dialog]')].find(d => /scheduled posts/i.test(d.innerText));
      if (!dlg) return null;
      const menus = [...dlg.querySelectorAll('button[aria-label^="Actions menu for scheduled post"]')];
      return menus.map((m, i) => {
        const row = m.closest('li') || m.parentElement.parentElement;
        return {index: i, when: m.getAttribute('aria-label').replace(/^Actions menu for scheduled post on /, ''),
                text: (row.innerText || '').split(NL).map(s => s.trim()).filter(Boolean).join(' | ')};
      });
    }"""

    def open_scheduled_dialog(self):
        self.open_composer()
        self.page.locator(".share-creation-state button[aria-label='Schedule post']").click(timeout=10000)
        view = self.page.get_by_role("button", name="View all scheduled posts")
        view.first.wait_for(state="visible", timeout=15000)
        view.first.click(timeout=10000)
        deadline = time.time() + 20
        while time.time() < deadline:
            rows = self.page.evaluate(self.SCHED_ROWS)
            if rows is not None:
                time.sleep(1.5)
                return self.page.evaluate(self.SCHED_ROWS)
            time.sleep(0.5)
        die("the scheduled-posts dialog did not open; buttons=%s" % self.buttons()[:12])

    def close_scheduled_dialog(self):
        """Back to the composer, then discard the (empty) composer."""
        back = self.page.get_by_role("button", name="Back to post creation")
        if back.count():
            self.press(back.first, "Back to post creation")
            time.sleep(1)
        back2 = self.dialog().get_by_role("button", name="Back", exact=True)
        if back2.count():
            self.press(back2.first, "Back")
            time.sleep(1)
        self.discard("closing the scheduled-posts view")

    # -- submit ------------------------------------------------------------

    def submit(self, label, first):
        """Press Post or Schedule, then keep this tab open until the upload is done.

        LinkedIn uploads the video from this tab, after the click, so closing
        it early cuts the video off. A video is up when LinkedIn has answered
        2xx to requests that carried at least as many bytes as the file holds.
        Only such an answer is progress: a request that starts, fails or is
        retried is not. With no progress for UPLOAD_STALL, or at UPLOAD_CAP,
        the run ends in a FAIL that says the button was clicked. The caller
        reads that as unconfirmed: never as posted, never as safe to repeat.

        The wait runs on the page's own clock (wait_for_timeout), not on
        time.sleep. Playwright's sync API delivers no event while Python
        sleeps, so the old loop never saw an upload finish: of the 24 waits in
        the Reposter's log to 11 Dec 2026, 18 end at 134 or 135 s, its own two
        timers added up, and 6 at 20 or 21 s, its shortest wait.

        The share-create request itself is not tracked: no run has recorded
        which request it is, and the wait does not guess. LinkedIn API calls
        (/voyager/api/) that complete after the click are logged by path, so
        the next live post names it."""
        pending = {}   # request -> when it started
        finished = []  # answered requests, not counted yet
        set_aside = set()

        def is_upload(r):
            return r.method in ("PUT", "POST") and ("upload" in r.url.lower() or "dms-uploads" in r.url)

        def started(r):
            if is_upload(r):
                pending[r] = time.time()

        def ended(r, how):
            pending.pop(r, None)
            set_aside.discard(r)
            if self.clicked and r.method in ("PUT", "POST"):
                if how == "finished":
                    finished.append(r)      # read in the loop: a handler may not call Playwright
                if r.method == "POST" and "/voyager/api/" in r.url:
                    log("after %s: POST %s %s" % (self.clicked, r.url.split("?")[0][:200], how))
                elif how == "failed" and is_upload(r):
                    log("upload request FAILED: %s" % r.url.split("?")[0][:200])

        self.page.on("request", started)
        self.page.on("requestfinished", lambda r: ended(r, "finished"))
        self.page.on("requestfailed", lambda r: ended(r, "failed"))
        btn = self.page.locator(".share-creation-state").get_by_role("button", name=label, exact=True)
        if btn.count() != 1:
            die("expected one %s button, found %d" % (label, btn.count()))
        btn.first.click(timeout=10000)
        clicked = time.time()
        self.clicked = label
        log("%s clicked" % label)
        self.watch_own_navigations()
        self.page.wait_for_selector(".share-creation-state", state="detached", timeout=90000)
        log("composer closed; waiting for the page to finish uploading")
        need, sent, biggest = self.video_bytes, 0, 0
        moved = told = quiet_since = time.time()
        up_at = None if need else clicked
        while True:
            self.page.wait_for_timeout(1000)
            now = time.time()
            while finished:
                r = finished.pop(0)
                size = body_bytes(r)
                if not (is_upload(r) or size >= UPLOAD_BODY):
                    continue
                status = r.response().status
                if not 200 <= status < 300:
                    log("upload request answered HTTP %d: %s" % (status, r.url.split("?")[0][:200]))
                elif size:
                    sent, biggest, moved = sent + size, max(biggest, size), now
            if up_at is None:
                if sent >= need:
                    up_at = quiet_since = now
                    log("video uploaded: %.1f of %.1f MB, %.0fs after %s"
                        % (sent / 1e6, need / 1e6, now - clicked, label))
                    continue
                # Nothing shows how far ONE request has got, so a big one is
                # given the time its size takes at UPLOAD_FLOOR on top. Until
                # the first is answered, it may be carrying the whole file.
                patience = UPLOAD_STALL + (biggest or need) / UPLOAD_FLOOR
                if now - clicked >= UPLOAD_CAP or now - moved >= patience:
                    die("%s was clicked but the video's upload did not finish: %.1f of %.1f MB after %.0fs, "
                        "the last progress %.0fs ago, so the post may be out"
                        % (label, sent / 1e6, need / 1e6, now - clicked, now - moved))
                if now - told >= 60:
                    told = now
                    log("uploading: %.1f of %.1f MB, %.0fs after %s" % (sent / 1e6, need / 1e6, now - clicked, label))
                continue
            # The video is up (or there is none). What is left is small. A
            # request pending for two minutes is taken for a long poll that
            # happened to match, not an upload; it must not hold the run.
            for r, t in pending.items():
                if now - t >= 120 and r not in set_aside:
                    set_aside.add(r)
                    log("set aside as a long poll after 120s pending: %s" % r.url[:300])
            live = [r.url for r in pending if r not in set_aside]
            if live:
                quiet_since = now
            elif now - quiet_since >= UPLOAD_QUIET:
                log("upload traffic %s (%.0fs after %s)"
                    % ("quiet, %d request(s) set aside" % len(set_aside) if set_aside else "finished",
                       now - clicked, label))
                return
            if now - up_at >= 600:
                log("upload traffic NOT finished 600s after the video was up; still pending: %s"
                    % "; ".join(u[:300] for u in live))
                return

    def watch_own_navigations(self):
        """From the press of Post on, the posting tab's document belongs to
        LinkedIn, not to us. Log each NEW document it loads by itself, so a
        run names what moved the tab instead of leaving it to a traceback.

        domcontentloaded, not framenavigated: framenavigated also fires for the
        single-page app's own history (same-document) navigations, which are
        harmless and would only be chased. domcontentloaded fires once per
        main-frame document."""
        tab = self.page
        tab.on("domcontentloaded", lambda _p: log("the posting tab loaded a new document by itself: %s"
                                                  % tab.url[:200]))

    def reopen_for_readback(self):
        """Close the posting tab and open a fresh working tab for the read-back.

        devthrottle-marketing, 10 and 11 Dec 2026 (videos M1fThTiqKYY and
        gnvYg-_8tq8): both posts went out, but the read-back's goto in the
        posting tab raised "Navigation ... is interrupted by another
        navigation" to a top-nav link (/mynetwork, then /notifications, each
        with LinkedIn's click tracking from the company-admin page). After two
        minutes of upload work that document starts navigations of its own,
        and our goto collides with them. The upload traffic has finished by
        now, and the goto it replaces left that document just the same, so
        closing it loses nothing. A fresh tab has never held anything but the
        published list.

        The fresh tab opens BEFORE the posting tab closes: the posting tab has
        a window of its own, and if that is Chrome's last window, closing it
        first can end the browser before the read-back has a tab."""
        fresh = open_working_tab(self.browser)
        fresh.on("filechooser", self._chooser)
        self.page.close()
        self.page = fresh
        log("read-back in a fresh tab; the posting tab is closed")

    def find_post(self, url, first, minutes):
        """The published list does not update live, so it is reloaded until the
        post shows or `minutes` pass. A navigation that fails other than by a
        timeout is a FAIL naming it: the post was clicked, so the caller must
        read it as unconfirmed, never as a crash."""
        deadline = time.time() + minutes * 60
        while time.time() < deadline:
            try:
                self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except PWTimeout:
                raise
            except PWError as exc:
                die("Post was clicked and the upload finished, but the read-back of the published list "
                    "failed: %s" % str(exc).splitlines()[0][:400])
            time.sleep(5)
            urn = self.page.evaluate(FIND_CARD, first)
            if urn:
                return urn
            time.sleep(10)
        return None

    def screenshot(self, path):
        self.page.bring_to_front()
        time.sleep(1)
        self.page.screenshot(path=path)

    def close(self):
        self.page.close()


# ---------------------------------------------------------------- commands

_LOCK = None


def connect(p, port):
    """Attach to Chrome, holding the one-run-per-browser lock for the rest of
    the process. Two Playwright clients on one Chrome block each other's
    navigations (measured 2026-09-09 14:34), so a second run waits its turn.

    devthrottle#4916: through attach_cdp, so the tabs other sessions left open
    in the shared profile are hidden from the attach and never waited on. The
    proxy it puts in place stops by itself when browser.close() disconnects."""
    global _LOCK
    _LOCK = BrowserLock(port)
    _LOCK.__enter__()
    try:
        browser, _proxy = attach_cdp(p, port)
        return browser
    except AttachError as exc:
        release()
        die(attach_error_text(exc))
    except PWError as exc:
        release()
        die("Chrome on port %d is running but the CDP attach did not finish (%s). The tabs "
            "already open are hidden from the attach, so the browser process itself is not "
            "answering DevTools commands" % (port, str(exc).splitlines()[0]))
    except BaseException:
        # anything else still gives the lock back before it propagates
        release()
        raise


def attach_page(p, a, shot):
    """connect() and the working tab, as one step that gives the lock back if
    the tab cannot be opened. open_working_tab dies on failure, and a die
    between connect() and the commands' own try/finally used to leave _LOCK
    held - harmless in a one-shot command, a fifteen-minute stall in the
    selftest, which runs cmd_post in process and carries on past SystemExit."""
    browser = connect(p, a.port)
    try:
        # devthrottle#4901: with the lock held, a dialog of this Chrome's is an
        # orphan and is cancelled; one owned by anything else refuses the run.
        cancel_orphan_dialogs(a.port)
        return browser, Page(browser, a.page, a.page_name, shot, a.port)
    except BaseException:
        try:
            browser.close()
        finally:
            release()
        raise


def release():
    """Give the browser back. Called whenever a session ends, so a caller that
    runs several commands in one process (the selftest) does not wait on a
    lock its own process holds (that stall cost 462s on 2026-09-09)."""
    global _LOCK
    if _LOCK is not None:
        _LOCK.__exit__(None, None, None)
        _LOCK = None


def cmd_post(a):
    files = [os.path.abspath(f) for f in (a.media or [])]
    for f in files:
        if not os.path.isfile(f):
            die("media not found: " + f)
    kinds = {("video" if f.lower().endswith(VIDEO_EXT) else "image" if f.lower().endswith(IMAGE_EXT) else "?")
             for f in files}
    if "?" in kinds:
        die("media must be video (%s) or images (%s)" % (", ".join(VIDEO_EXT), ", ".join(IMAGE_EXT)))
    if kinds == {"video", "image"} or (kinds == {"video"} and len(files) > 1):
        die("one video alone, or up to 20 images; not both")
    with open(a.text, encoding="utf-8") as f:
        text = f.read().strip()
    if not text:
        die("text file is empty")
    if len(text) > 3000:
        die("text is %d chars; the limit is 3000" % len(text))
    first = needle(text)
    if not first:
        die("text has no opening line to verify the post by")
    when = None
    if a.schedule:
        try:
            when = datetime.datetime.strptime(a.schedule, "%Y-%m-%d %H:%M")
        except ValueError:
            die("--schedule must be 'YYYY-MM-DD HH:MM' in the browser's local time")
        if when < datetime.datetime.now() + datetime.timedelta(minutes=30):
            die("--schedule must be at least 30 minutes from now")
        if when.minute % 15:
            die("--schedule minutes must be a multiple of 15 (LinkedIn's grid)")
    base = ", ".join(os.path.basename(f) for f in files) or "-"
    t0 = time.time()
    with sync_playwright() as p:
        browser, lp = attach_page(p, a, a.shot or "cc-linkedin")
        ok = False
        urn = None
        try:
            lp.ensure_empty_composer()
            if first in (lp.page.evaluate("() => document.body.innerText") or ""):
                lp.discard("post already on the page")
                print("RESULT already-posted file=%s" % base)
                ok = True
                return
            if files:
                lp.attach(files)
            lp.type_text(text)
            if files and not lp.media_still_attached():
                die("media is no longer attached after typing")
            if when:
                lp.set_schedule(when)
            if not a.submit:
                if a.shot:
                    lp.screenshot(a.shot)
                lp.discard("staged only, no --submit")
                print("RESULT staged file=%s shot=%s seconds=%.0f" % (base, a.shot or "-", time.time() - t0))
                ok = True
                return
            if when:
                lp.submit("Schedule", first)
                rows = lp.open_scheduled_dialog()
                hit = [r for r in rows if first in r["text"]]
                if len(hit) != 1:
                    die("Schedule was clicked but the scheduled-posts list holds %d posts beginning %r"
                        % (len(hit), first))
                log("scheduled post is listed: %s" % hit[0]["when"])
                lp.close_scheduled_dialog()
                print("RESULT scheduled file=%s when=\"%s\" listed=\"%s\" seconds=%.0f"
                      % (base, when.strftime("%Y-%m-%d %H:%M"), hit[0]["when"], time.time() - t0))
            else:
                lp.submit("Post", first)
                lp.reopen_for_readback()
                urn = lp.find_post(lp.admin, first, 5)
                if not urn:
                    die("Post was clicked and the upload finished, but no post beginning %r is on "
                        "the published list after 5 minutes" % first)
                log("post is on the page: %s" % urn)
                print("RESULT posted file=%s urn=%s url=https://www.linkedin.com/feed/update/%s/ seconds=%.0f"
                      % (base, urn, urn, time.time() - t0))
            ok = True
            if a.shot:
                lp.screenshot(a.shot)
        except PWTimeout as exc:
            log("timeout: %s" % str(exc).splitlines()[0])
            log("buttons visible: %s" % lp.buttons()[:14])
            shot = (a.shot or "cc-linkedin") + ".fail.png"
            try:
                lp.screenshot(shot)
            except Exception:
                pass
            die("timed out; see %s" % shot)
        except PWError as exc:
            # Once Post (or Schedule) is clicked the post may be out, so a
            # playwright Error anywhere after it (the upload wait, the fresh
            # tab, the read-back's evaluate, the last screenshot) is one FAIL
            # saying so: the caller records it unconfirmed and never retries.
            # Before the click it is not a post at all and propagates as before.
            if not lp.clicked:
                raise
            ok = False
            seen = ("and %s is on the page" % urn) if urn else "so the post may be out"
            die("%s was clicked, %s, but the run then failed: %s"
                % (lp.clicked, seen, str(exc).splitlines()[0][:400]))
        finally:
            if not ok:
                try:
                    if lp.composer_open() or lp.live_dialog().count():
                        lp.discard("clearing up after failure", fatal=False)
                except SystemExit:
                    raise
                except Exception as exc:
                    log("could not clear up: %s" % exc)
            # The tab closes on every path, a published post included (owner, 9 Nov 2026: a tab
            # stays open only until the post is live, then the agent closes it). It used to be
            # left open on the published post, and those tabs piled up in the profile.
            lp.close()
            browser.close()
            release()
            if close_file_dialogs("the run", a.port):
                die("a native 'Open' file dialog was spawned during the run; cancelled it")
            # Choosers are intercepted, so the OS dialog no longer proves a
            # keystroke landed on something that opens one. "Add media" opens
            # at most one; any more is that mis-click. After a failure the
            # cause stays the last FAIL line, so the count is only logged.
            stray = lp.choosers - (1 if files else 0)
            if stray > 0:
                msg = ("%d file chooser(s) opened during the run, %d more than 'Add media' "
                       "accounts for: a keystroke landed on something that opens one" % (lp.choosers, stray))
                if ok:
                    die(msg)
                log(msg)


def cmd_scheduled(a):
    with sync_playwright() as p:
        browser, lp = attach_page(p, a, "")
        try:
            rows = lp.open_scheduled_dialog()
            if not rows:
                print("no scheduled posts")
            for r in rows:
                print("%s  %s" % (r["when"], r["text"][:200]))
            lp.close_scheduled_dialog()
        finally:
            lp.close()
            browser.close()
            release()


def cmd_unschedule(a):
    with sync_playwright() as p:
        browser, lp = attach_page(p, a, "")
        try:
            rows = lp.open_scheduled_dialog()
            hit = [r for r in rows if a.match in r["text"]]
            if len(hit) != 1:
                die("expected exactly one scheduled post containing %r, found %d" % (a.match, len(hit)))
            when = hit[0]["when"]
            menu = lp.page.get_by_role("button", name="Actions menu for scheduled post on " + when, exact=True)
            if menu.count() != 1:
                die("expected one actions menu for %r, found %d" % (when, menu.count()))
            menu.first.click(timeout=10000)
            item = lp.page.get_by_role("button", name="Delete post", exact=True)
            if item.count() == 0:
                item = lp.page.get_by_text("Delete post", exact=True)
            item.first.wait_for(state="visible", timeout=10000)
            item.first.click(timeout=10000)
            confirm = lp.page.get_by_role("button", name=re.compile(r"^Delete( post)?$"))
            confirm.first.wait_for(state="visible", timeout=10000)
            lp.press(confirm.first, "Delete (confirm)")
            deadline = time.time() + 20
            while time.time() < deadline:
                rows = lp.page.evaluate(lp.SCHED_ROWS) or []
                if not [r for r in rows if a.match in r["text"]]:
                    break
                time.sleep(1)
            else:
                die("the scheduled post %r is still listed after Delete" % when)
            log("scheduled post for %s is gone from the list" % when)
            lp.close_scheduled_dialog()
            print("RESULT unscheduled when=\"%s\"" % when)
        finally:
            lp.close()
            browser.close()
            release()


def main():
    ap = argparse.ArgumentParser(prog="cc-linkedin", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--page", required=True, help="LinkedIn Page (organization) numeric id")
        sp.add_argument("--port", type=int, default=9224, help="Chrome remote debugging port (default 9224)")

    sp = sub.add_parser("post", help="stage, post, or schedule a post")
    common(sp)
    sp.add_argument("--page-name", required=True, help="exact Page name the composer must show")
    sp.add_argument("--text", required=True, help="UTF-8 text file, <= 3000 chars")
    sp.add_argument("--media", action="append", help="one video, or repeat for up to 20 images")
    sp.add_argument("--schedule", help="'YYYY-MM-DD HH:MM' local time, 15-minute grid")
    sp.add_argument("--submit", action="store_true", help="press Post/Schedule. Default stages and discards.")
    sp.add_argument("--shot", help="write a screenshot here (brings the tab to the front for it)")
    sp.set_defaults(fn=cmd_post)

    sp = sub.add_parser("scheduled", help="list the Page's scheduled posts")
    common(sp)
    sp.add_argument("--page-name", required=True, help="exact Page name the composer must show")
    sp.set_defaults(fn=cmd_scheduled)

    sp = sub.add_parser("unschedule", help="delete one scheduled post")
    common(sp)
    sp.add_argument("--page-name", required=True, help="exact Page name the composer must show")
    sp.add_argument("--match", required=True, help="words that appear in exactly one scheduled post")
    sp.set_defaults(fn=cmd_unschedule)

    # -- Phase 1: comments and reactions (cc_linkedin_kit/comments.py) --------------------
    from cc_linkedin_kit import comments as C

    def post_verb(name, fn, help_, text=False, expect=True, extra=None):
        sp = sub.add_parser(name, help=help_)
        sp.add_argument("url", help="post permalink (contains urn:li:activity:...)")
        sp.add_argument("--port", type=int, default=9224)
        if expect:
            sp.add_argument("--expect", help="a phrase that must be in the post, or the verb refuses")
        if text:
            sp.add_argument("--text", help="the text")
            sp.add_argument("--text-file", help="UTF-8 file holding the text")
        for args, kw in (extra or []):
            sp.add_argument(*args, **kw)
        sp.set_defaults(fn=fn)

    post_verb("read-post", C.read_post, "print a post as JSON", expect=False)
    post_verb("read-comments", C.read_comments, "print every comment as JSON, one per line", expect=False)
    post_verb("comment", C.comment, "comment on a post", text=True)
    post_verb("reply", C.reply, "reply to one comment", text=True,
              extra=[(("--to",), {"required": True, "help": "words that appear in exactly one comment"})])
    post_verb("delete-comment", C.delete_comment, "delete one of our comments", expect=False,
              extra=[(("--match",), {"required": True, "help": "words that appear in exactly one comment"})])
    post_verb("react", C.react, "react to a post",
              extra=[(("--kind",), {"default": "like", "help": "like, celebrate, support, love, insightful, funny"})])
    post_verb("unreact", C.unreact, "remove our reaction", expect=False)
    post_verb("delete-post", C.delete_post, "delete one of our posts",
              extra=[(("--shot",), {"help": "on failure, write <shot>.fail.png"})])

    # -- Phase 2: reading people, companies, search, notifications, stats ----
    from cc_linkedin_kit import people as P

    sp = sub.add_parser("read-profile", help="print one person's profile as JSON")
    sp.add_argument("url", help="a /in/ profile URL, or just the slug")
    sp.add_argument("--expect", help="a phrase that must appear in the top card, or the verb refuses")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=P.read_profile)

    sp = sub.add_parser("read-company", help="print one company page as JSON")
    sp.add_argument("url", help="a /company/ URL, or just the slug")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=P.read_company)

    from cc_linkedin_kit import search as Q

    sp = sub.add_parser("search-people", help="search people, print each result as JSON")
    sp.add_argument("query", help="what to search for")
    sp.add_argument("--company", help="narrow to a current company")
    sp.add_argument("--title", help="narrow to a job title")
    sp.add_argument("--location", help="narrow to a location")
    sp.add_argument("--limit", type=int, default=25, help="rows to return (hard cap 100)")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=Q.search_people)

    sp = sub.add_parser(
        "search-posts", help="search posts, print each result as JSON",
        description="Search posts and print each result as JSON. "
                    "SIDE EFFECT, STATED BECAUSE IT IS ONE (ruling R16, 2026-09-09): a "
                    "content-search card carries no post address anywhere in its DOM, so this "
                    "verb takes each one the way a person does - it opens the card's control "
                    "menu and presses 'Copy link to post', which writes to YOUR SYSTEM "
                    "CLIPBOARD. Whatever was on the clipboard is read first and put back "
                    "afterwards, and the RESULT line says whether that worked. Clipboard "
                    "contents this tool cannot read as text - an image, a file - cannot be "
                    "restored, and the run says so rather than pretending otherwise. The "
                    "clipboard permission it grants the browser is a temporary override and is "
                    "reset before the command exits.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("query", help="what to search for")
    sp.add_argument("--limit", type=int, default=25, help="rows to return (hard cap 100)")
    sp.add_argument("--resolve", action="store_true",
                    help="follow each short link in the browser to fill permalink (capped at 10 rows)")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=Q.search_posts)

    from cc_linkedin_kit import account as A

    sp = sub.add_parser("notifications", help="print the notifications page as JSON, one row per line")
    sp.add_argument("--limit", type=int, default=25)
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=A.notifications)

    sp = sub.add_parser("stats", help="print a Page's own analytics as JSON")
    sp.add_argument("--page", required=True, help="LinkedIn Page (organization) numeric id")
    sp.add_argument("--page-name", help="exact Page name the analytics screen must show")
    sp.add_argument("--days", type=int, default=30,
                    help="window to drive the control to: 7, 15 or 30. 0 reports the window on screen.")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=A.stats)

    # -- Phase 3: the invitations we sent ------------------------------------
    from cc_linkedin_kit import connections as N

    sp = sub.add_parser(
        "withdraw", help="withdraw one invitation we sent",
        description="Withdraw ONE outstanding invitation, from the invitation manager's "
                    "Sent tab. Staged by default: without --submit it finds the row, names "
                    "the person twice, reports the age the page displays, and presses "
                    "NOTHING. "
                    "IT SPENDS SOMETHING THAT CANNOT BE GOT BACK: LinkedIn restricts "
                    "inviting the same person again after a withdrawal, and the RESULT line "
                    "carries what the live surface said about that - including saying that "
                    "it said nothing, which is what was measured on 2026-09-10. "
                    "The control is an ANCHOR whose href is the feed, so a click the page "
                    "does not swallow navigates away and withdraws nothing, silently; this "
                    "verb asserts afterwards that it is still on the invitation manager and "
                    "that the list is exactly one shorter with the page's own count "
                    "agreeing.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("url", help="the person's profile URL, or just the /in/ slug")
    sp.add_argument("--expect-name", help="the person's name as the withdraw control states "
                                          "it. REQUIRED with --submit (design rule 0.3).")
    sp.add_argument("--older-than-months", type=int,
                    help="refuse unless the age the page DISPLAYS proves at least this many "
                         "whole months. LinkedIn rounds down, so '3 months ago' proves three "
                         "and an age this cannot parse refuses rather than guesses.")
    sp.add_argument("--submit", action="store_true",
                    help="actually withdraw it. Default stages and presses nothing.")
    sp.add_argument("--dump", help="write everything the run measured to this JSON file")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=N.withdraw)

    sp = sub.add_parser(
        "connect", help="stage (default) or send ONE invitation to connect to ONE person",
        description="Open the person's profile, find the invite control (on the top card or "
                    "behind More) the way read-profile does, and open LinkedIn's own "
                    "invitation modal from its address - the card's Connect is NEVER pressed. "
                    "With a note, add it, read it back against the page's own counter, and "
                    "refuse a note over the limit the modal states. STAGED BY DEFAULT: the "
                    "modal is then dismissed and a reload proves the invite control is still "
                    "there and nothing is Pending; while it is open, invitation-shaped "
                    "requests are blocked in the browser. --submit sends, and REQUIRES "
                    "--expect-name: the top card and the modal must both name that person. "
                    "Proof of send is LinkedIn's own Pending control after a reload. "
                    "RESULT connect staged|sent|already-pending|already-connected|refused.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("url", help="the person's profile URL, or just the /in/ slug")
    note = sp.add_mutually_exclusive_group()
    note.add_argument("--note", help="a note to add to the invitation")
    note.add_argument("--note-file", help="UTF-8 file holding the note")
    sp.add_argument("--expect-name", help="the person's name as the profile shows it. "
                                          "REQUIRED with --submit (design rule 0.3).")
    sp.add_argument("--submit", action="store_true",
                    help="send the invitation. Default stages, dismisses, and sends nothing.")
    sp.add_argument("--shot", help="write a screenshot of the filled-in modal here "
                                   "(brings the tab to the front for it)")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=N.connect)

    # -- Phase 3: the owner's own messages (read only) ------------------------
    from cc_linkedin_kit import inbox as I

    sp = sub.add_parser(
        "read-inbox", help="print the conversation list as JSON, one row per line",
        description="Print the messaging conversation list, one JSON row per line. "
                    "OPENS NO CONVERSATION: the list is read through /messaging/compose/, "
                    "whose reading pane holds an empty draft, and the run re-reads the "
                    "list at the end and FAILS if any row that was unread is now read or "
                    "gone. Every position in the range it prints is read, or it FAILS: the "
                    "list is virtualised and a skipped row is never passed over silently. "
                    "The rows carry no thread URL (none exists until a row is "
                    "opened); each carries a thread_ref that read-thread accepts.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("--limit", type=int, default=20, help="rows to return (hard cap 100)")
    sp.add_argument("--unread", action="store_true",
                    help="press the page's own Unread filter and list only those")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=I.read_inbox)

    sp = sub.add_parser(
        "read-thread", help="print one conversation's messages as JSON (MARKS IT READ)",
        description="Print every message in one conversation, one JSON row per line. "
                    "THIS MARKS THE CONVERSATION READ, and the other person may be shown a "
                    "read receipt. There is no way to read a thread without opening it, so "
                    "the RESULT line always says marked_read=true. It counts against the "
                    "capped daily view budget. Nothing inside the thread is clicked and no "
                    "key is pressed. A /in/ profile URL opens the conversation with that one "
                    "1st-degree connection through the profile's own Message control, as "
                    "`message` does: two capped views (the profile and the conversation). "
                    "Use it when read-inbox does not list the person, or lists them twice.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("target", help="a /in/ profile URL or slug, a /messaging/thread/<id>/ URL, "
                                   "or a thread_ref from read-inbox")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=I.read_thread)

    # -- Phase 3: one direct message to one person ------------------------------
    from cc_linkedin_kit import messaging as M

    sp = sub.add_parser(
        "message", help="stage (default) or send ONE direct message to ONE person",
        description="Open one conversation, type the message, read it back, screenshot. "
                    "STAGED BY DEFAULT: without --submit the composer is then cleared and "
                    "proven empty, and a reload proves the conversation's last message is "
                    "unchanged - nothing is sent. --leave stops before clearing so a person can "
                    "press Send. --submit sends, and REQUIRES --expect-name: the page must name "
                    "that person as the one participant, and a text opening 'Hi/Hey/Hello X' "
                    "must greet their first name, or it refuses and sends nothing. Enter is "
                    "never pressed (line breaks are Shift+Enter) and the message count is "
                    "asserted unchanged between typing and Send. Proof of send is the text, "
                    "under our name, in the conversation after a reload. OPENING THE "
                    "CONVERSATION MARKS IT READ on every route, and the RESULT line says "
                    "marked_read=true.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sp.add_argument("target", help="a /in/ profile URL or slug, a /messaging/thread/<id>/ URL, "
                                   "or a thread_ref from read-inbox")
    sp.add_argument("--text", help="the message")
    sp.add_argument("--text-file", help="UTF-8 file holding the message")
    sp.add_argument("--expect-name", help="the participant's name as the conversation shows it. "
                                          "REQUIRED with --submit (design rule 0.3).")
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--submit", action="store_true",
                      help="press Send. Default stages, clears, and sends nothing.")
    mode.add_argument("--leave", action="store_true",
                      help="stage, and leave the text typed in the composer for a person to send")
    sp.add_argument("--shot", help="write a screenshot of the typed message here "
                                   "(brings the tab to the front for it)")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=M.message)

    from cc_linkedin_kit import selftest as T
    sp = sub.add_parser("selftest",
                        help="run every verb on things we own, leaving nothing behind")
    sp.add_argument("--post", help="permalink of a post WE authored (comments go here). REQUIRED: pass it here, or record it in the machine's selftest fixtures file (R20). The run FAILS without it either way.")
    sp.add_argument("--page", help="Page id for the publish + delete-post round trip, and for stats")
    sp.add_argument("--page-name", help="exact Page name")
    sp.add_argument("--profile", default="https://www.linkedin.com/in/sorenfrederiksen/",
                    help="the owner's own profile (row P2-1)")
    sp.add_argument("--profile-expect", default=T.SOREN_EXPECT,
                    help="what the owner's own profile says, field by field, for row P2-1: "
                         + T.EXPECT_SYNTAX)
    sp.add_argument("--other-profile",
                    help="a 1st- or 2nd-degree profile URL for rows P2-2 and P2-2b. REQUIRED "
                         "and never committed: this repository is public. Without it the run "
                         "fails.")
    sp.add_argument("--other-expect",
                    help="what THAT profile says, read off the screen by a person, for row "
                         "P2-2. REQUIRED and never committed. " + T.EXPECT_SYNTAX)
    sp.add_argument("--menu-profile",
                    help="row P2-10, and the shape both defects of 2026-09-09 appeared on: a "
                         "profile whose invitation is a MENU ITEM behind More rather than a "
                         "control on the top card, AND whose top card states no current employer. "
                         "REQUIRED and never committed. Without it the More-menu path never runs "
                         "and the empty-employer guard is never exercised.")
    sp.add_argument("--menu-expect",
                    help="what THAT profile says, for row P2-10. REQUIRED, never committed, and "
                         "its company must be none. " + T.EXPECT_SYNTAX)
    sp.add_argument("--pending-profile",
                    help="row P2-11: a profile we have ALREADY SENT an invitation to, which has "
                         "not been accepted, so its top card reads Pending. REQUIRED and never "
                         "committed. No other fixture reaches that state, and none of it can be "
                         "fabricated - an invitation has to have been sent to a real person.")
    sp.add_argument("--company", default="centerconsulting-inc", help="company slug (row P2-4)")
    sp.add_argument("--query-people", default="Soren Frederiksen mindzie",
                    help="people search whose first row is the owner (row P2-5)")
    sp.add_argument("--query-posts", default="mindzie", help="content search (row P2-6)")
    sp.add_argument("--port", type=int, default=9224)
    sp.set_defaults(fn=T.run)

    # devthrottle#4901: every verb says what its capped views are for. The
    # default is outreach, which stops short of the reply reserve; only a
    # caller that names a reply read reaches the whole daily cap.
    for name, sp in sub.choices.items():
        sp.add_argument("--views-for", choices=Pace.VIEW_PURPOSES, default="outreach",
                        help="what this run's capped views are for. 'reply' (reading or "
                             "answering a reply) may use the whole %d a day; 'outreach', the "
                             "default, stops %d short of it so reply reads always have room."
                             % (Pace.VIEW_CAP, Pace.REPLY_RESERVE))

    a = ap.parse_args()
    set_view_purpose(a.views_for)
    a.fn(a)


if __name__ == "__main__":
    main()
