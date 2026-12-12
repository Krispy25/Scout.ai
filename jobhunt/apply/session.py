"""Open the application in a real browser, fill it, and stop before Submit.

Fields jobhunt is sure about are filled. Fields that need you are filled with
a guess when there is one and outlined in amber (red if required and empty),
with a note. You check the form, fix anything, and press Submit yourself.
When you're done, jobhunt reads the form back and remembers your answers for
next time.

Playwright's sync API has to stay on one thread, so each session runs in its
own thread and takes commands through a queue.
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .answers import Answer, SavedAnswers, decide, norm
from .fields import Field, has_captcha, read_fields

log = logging.getLogger(__name__)

HIGHLIGHT_JS = r"""
([items]) => {
  const css = document.getElementById('jh-style') || Object.assign(document.createElement('style'), {id: 'jh-style'});
  css.textContent = `
    .jh-ask { outline: 3px solid #f59e0b !important; outline-offset: 2px; border-radius: 4px; }
    .jh-need { outline: 3px solid #ef4444 !important; outline-offset: 2px; border-radius: 4px; }
    .jh-sure { box-shadow: 0 0 0 2px rgba(16,185,129,.55) !important; border-radius: 4px; }
    .jh-note { display: block; font: 600 12px/1.4 system-ui, sans-serif; color: #92400e; background: #fef3c7;
               border-radius: 6px; padding: 3px 8px; margin: 4px 0; width: fit-content; }
    .jh-note.need { color: #991b1b; background: #fee2e2; }
    #jh-bar { position: fixed; z-index: 2147483647; left: 50%; bottom: 18px; transform: translateX(-50%);
              font: 600 13px/1.4 system-ui, sans-serif; background: #111827; color: #fff; padding: 10px 16px;
              border-radius: 999px; box-shadow: 0 10px 30px rgba(0,0,0,.35); }
    #jh-bar b { color: #a5b4fc; }`;
  document.head.appendChild(css);
  document.querySelectorAll('.jh-note').forEach(n => n.remove());
  for (const it of items) {
    const els = document.querySelectorAll(`[data-jh-id="${it.jh}"]`);
    els.forEach(el => el.classList.remove('jh-ask', 'jh-need', 'jh-sure'));
    const target = els[els.length - 1];
    if (!target) continue;
    const box = it.type === 'radio' || it.type === 'checkboxes' ? (target.closest('fieldset') || target.parentElement) : target;
    box.classList.add(it.status === 'sure' ? 'jh-sure' : (it.empty && it.required ? 'jh-need' : 'jh-ask'));
    if (it.status !== 'sure') {
      const note = document.createElement('span');
      note.className = 'jh-note' + (it.empty && it.required ? ' need' : '');
      note.textContent = 'jobhunt: ' + it.note;
      (box.parentElement || box).insertBefore(note, box.nextSibling);
    }
  }
}
"""

BAR_JS = r"""
([sure, ask]) => {
  let bar = document.getElementById('jh-bar');
  if (!bar) { bar = document.createElement('div'); bar.id = 'jh-bar'; document.body.appendChild(bar); }
  bar.innerHTML = `jobhunt filled <b>${sure}</b> fields · <b>${ask}</b> need you (outlined) · check everything, then press Submit yourself`;
}
"""


@dataclass
class FillReport:
    url: str
    filled: int = 0
    ask: list[dict] = field(default_factory=list)       # {label, reason, required}
    sensitive: list[str] = field(default_factory=list)  # kinds present on the form
    captcha: bool = False
    error: str | None = None
    learned: int = 0
    checked: int = 0     # fields Scout filled and was sure of, read back when you finished
    corrected: int = 0   # how many of those you changed (lower = Scout's answers are better)
    answers: list[Answer] = field(default_factory=list)

    @property
    def all_sure(self) -> bool:
        return not self.ask and self.filled > 0


def _frame(page, f: Field):
    return page.frames[f.frame] if f.frame < len(page.frames) else page.main_frame


def fill_one(page, a: Answer) -> bool:
    """Put one answer into the page. Returns True if something was filled."""
    f, v = a.field, a.value
    if v in (None, "", []):
        return False
    fr = _frame(page, f)
    loc = fr.locator(f.selector)
    try:
        if f.type == "file":
            if not Path(str(v)).exists():
                return False
            loc.first.set_input_files(str(v))
        elif f.type == "select":
            loc.first.select_option(label=str(v))
        elif f.type == "radio":
            for i in range(loc.count()):
                el = loc.nth(i)
                lab = el.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : e.closest('label')?.innerText || e.value)")
                if norm(lab) == norm(str(v)) or norm(el.get_attribute("value") or "") == norm(str(v)):
                    el.check()
                    break
            else:
                return False
        elif f.type == "checkboxes":
            wanted = {norm(x) for x in (v if isinstance(v, list) else str(v).split(";"))}
            for i in range(loc.count()):
                el = loc.nth(i)
                lab = el.evaluate("e => (e.labels && e.labels[0] ? e.labels[0].innerText : e.closest('label')?.innerText || e.value)")
                if norm(lab) in wanted:
                    el.check()
        elif f.type == "checkbox":
            if str(v).lower() in ("yes", "true", "1", "on"):
                loc.first.check()
        elif f.type == "combobox":  # React-style dropdowns (newer Greenhouse boards)
            loc.first.click()
            loc.first.fill(str(v))
            page.keyboard.press("Enter")
        else:
            loc.first.fill(str(v))
        return True
    except Exception as e:  # one stubborn field shouldn't stop the rest
        log.info("couldn't fill %r: %s", f.label, e)
        return False


def fill_page(page, answers: list[Answer], highlight: bool = True,
              only: set[int] | None = None) -> FillReport:
    """Fill answers and highlight the form. only: fill just these answer numbers and
    leave the rest of the page as it is (so your own edits in the window stay)."""
    rep = FillReport(url=page.url, answers=answers)
    items = []
    for n, a in enumerate(answers):
        if only is None or n in only:
            ok = fill_one(page, a)
        else:
            ok = a.value not in (None, "", []) and getattr(a, "_filled", True)
        a._filled = ok
        if a.sensitive and a.sensitive not in rep.sensitive:
            rep.sensitive.append(a.sensitive)
        if a.sure and ok:
            rep.filled += 1
            status = "sure"
        else:
            if a.sure and not ok:
                a.status, a.note = "ask", a.note or "couldn't fill this automatically"
            reason = a.note or ("guess, check it" if ok else "needs your answer")
            rep.ask.append({"label": a.field.label, "reason": reason, "required": a.field.required})
            status = "ask"
        items.append({"jh": a.field.jh, "frame": a.field.frame, "type": a.field.type, "status": status,
                      "required": a.field.required, "empty": not ok,
                      "note": (a.note or ("check this guess" if ok else "needs your answer"))})
    rep.captcha = has_captcha(page)
    if highlight:
        for i, fr in enumerate(page.frames):
            mine = [x for x in items if x["frame"] == i]
            if mine:
                try:
                    fr.evaluate(HIGHLIGHT_JS, [mine])
                except Exception:
                    pass
        try:
            page.evaluate(BAR_JS, [rep.filled, len(rep.ask)])
        except Exception:
            pass
    return rep


def learn(page, answers: list[Answer], saved: SavedAnswers, stats: dict | None = None) -> int:
    """Read the form back; remember what you typed or changed.

    stats (optional) gets "checked": text fields Scout filled on its own and was sure of,
    and "corrected": how many of those you changed, so Scout can track form accuracy."""
    now = {(f.frame, f.jh): f for f in read_fields(page)}
    learned = 0
    checked = corrected = 0
    for a in answers:
        f = now.get((a.field.frame, a.field.jh))
        if f is None or f.type == "file" or a.sensitive == "legal":
            continue
        val = f.value.strip() if isinstance(f.value, str) else f.value
        mine = a.sure and a.source != "user" and isinstance(a.value, str) and a.value.strip()
        if mine:
            checked += 1
            corrected += bool(val) and val != a.value.strip()
        if val and val != (a.value if isinstance(a.value, str) else None):
            saved.set(a.field.label, val)
            learned += 1
    if learned:
        saved.save()
    if stats is not None:
        stats["checked"] = stats.get("checked", 0) + checked
        stats["corrected"] = stats.get("corrected", 0) + corrected
    return learned


def open_application(page, url: str) -> None:
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    # Greenhouse job pages put the form under an "Apply" button or #app
    for text in ("Apply for this job", "Apply now", "Apply"):
        try:
            btn = page.get_by_role("button", name=text, exact=False).first
            if btn.is_visible(timeout=500) and not page.locator("input[type=email]").count():
                btn.click()
                page.wait_for_timeout(1200)
                break
        except Exception:
            continue


class ApplySession(threading.Thread):
    """One open application. start() opens and fills; finish() learns and closes."""

    def __init__(self, url: str, app: dict, saved_path: str | Path, *, resume_pdf: str | None = None,
                 job: dict | None = None, resume_text: str = "", ollama=None, model: str | None = None,
                 headless: bool = False, profile_dir: str | Path | None = None, browser_channel: str = "chrome",
                 cover_letter: str | None = None, cover_text: str | None = None):
        super().__init__(daemon=True)
        self.url, self.app, self.saved = url, app, SavedAnswers(saved_path)
        self.kw = dict(resume_pdf=resume_pdf, job=job, resume_text=resume_text, ollama=ollama, model=model,
                       cover_letter=cover_letter, cover_text=cover_text)
        self.screenshot_path: str | Path | None = None   # set before finish(submit=True) to keep a picture
        self.confirmation: str | None = None             # the site's own "thanks for applying" words
        self.headless, self.profile_dir, self.channel = headless, profile_dir, browser_channel
        self.commands: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.done = threading.Event()
        self.report: FillReport | None = None
        self.state = "opening"   # opening | waiting | closed | failed
        self.submit_clicked = False
        self.answers: list[Answer] = []

    def _ask(self, cmd: str, arg=None, timeout: float = 60):
        """Run a command on the browser thread and wait for its reply."""
        if self.state != "waiting":
            raise RuntimeError(f"the application window isn't open (state: {self.state})")
        reply: queue.Queue = queue.Queue()
        self.commands.put((cmd, arg, reply))
        try:
            ok, value = reply.get(timeout=timeout)
        except queue.Empty:
            raise RuntimeError("the browser didn't answer in time") from None
        if not ok:
            raise RuntimeError(value)
        return value

    def set_answers(self, values: dict[int, object], remember: bool = True) -> FillReport:
        """Fill fields by their number in self.answers (answers you gave, e.g. through Claude).
        Those become "sure"; the page highlights are redrawn. remember=False: don't save them
        to answers.json (an approved draft written for one job shouldn't be reused elsewhere)."""
        return self._ask("answer" if remember else "answer_once", values)

    def finish(self, submit: bool = False, timeout: float = 60) -> FillReport | None:
        """Learn your answers and close the browser. submit=True clicks Submit first (auto mode only)."""
        self.commands.put(("finish", submit))
        self.done.wait(timeout)
        return self.report

    def _launch(self, p):
        args = ["--no-sandbox"] if self.headless else []
        kwargs = dict(headless=self.headless, args=args, no_viewport=not self.headless)
        last: Exception | None = None
        for channel in (self.channel, None):
            try:
                if self.profile_dir:
                    ctx = p.chromium.launch_persistent_context(str(self.profile_dir), channel=channel, **kwargs)
                    return ctx, (ctx.pages[0] if ctx.pages else ctx.new_page())
                browser = p.chromium.launch(channel=channel, headless=self.headless, args=args)
                ctx = browser.new_context()
                return ctx, ctx.new_page()
            except Exception as e:
                last = e
                continue
        raise RuntimeError(f"Couldn't open a browser ({last}). Install Chrome, or run: python -m playwright install chromium")

    def run(self) -> None:
        from playwright.sync_api import sync_playwright

        try:
            with sync_playwright() as p:
                ctx, page = self._launch(p)
                try:
                    open_application(page, self.url)
                    fields = read_fields(page)
                    answers = decide(fields, self.app, self.saved, **self.kw)
                    self.answers = answers
                    self.report = fill_page(page, answers)
                    self.state = "waiting"
                    self.ready.set()
                    while True:
                        try:
                            cmd, arg, *rest = self.commands.get(timeout=1)
                        except queue.Empty:
                            if not ctx.pages:       # you closed the window
                                break
                            continue
                        reply = rest[0] if rest else None
                        if cmd in ("answer", "answer_once"):
                            try:
                                remembered = 0
                                for i, value in arg.items():
                                    a = answers[int(i)]
                                    a.value, a.status, a.note = value, "sure", ""
                                    a.source = "user" if cmd == "answer" else "approved"
                                    # remembered for next time, like answers typed in the window
                                    if cmd == "answer" and value not in (None, "", []) and a.field.type != "file" \
                                            and a.sensitive != "legal":
                                        self.saved.set(a.field.label, value)
                                        remembered += 1
                                if remembered:
                                    self.saved.save()
                                learned_before = self.report.learned + remembered
                                self.report = fill_page(page, answers, only={int(i) for i in arg})
                                self.report.learned = learned_before
                                reply.put((True, self.report))
                            except Exception as e:
                                reply.put((False, f"couldn't fill those fields: {e}"))
                            continue
                        if cmd == "finish":
                            if ctx.pages:
                                stats: dict = {}
                                self.report.learned += learn(page, answers, self.saved, stats)
                                self.report.checked = stats.get("checked", 0)
                                self.report.corrected = stats.get("corrected", 0)
                                if arg:
                                    self.submit_clicked = click_submit(page)
                                    self.confirmation = confirmation_text(page)
                                    if self.screenshot_path:
                                        try:
                                            page.screenshot(path=str(self.screenshot_path), full_page=True)
                                        except Exception as e:
                                            log.info("no confirmation screenshot: %s", e)
                            break
                finally:
                    try:
                        ctx.close()
                    except Exception:
                        pass
            self.state = "closed"
        except Exception as e:
            log.exception("apply session failed")
            self.report = self.report or FillReport(url=self.url)
            self.report.error = str(e)
            self.state = "failed"
        finally:
            self.ready.set()
            self.done.set()


CONFIRM = re.compile(r"(?i)thank(s| you) for (applying|your (application|interest))|application (has been )?"
                     r"(submitted|received)|we('|’)ve received your application|successfully submitted")


def confirmation_text(page) -> str | None:
    """The sentence the site showed after Submit, if it said thanks."""
    try:
        body = page.inner_text("body", timeout=3000)
    except Exception:
        return None
    m = CONFIRM.search(body)
    if not m:
        return None
    start = max(0, body.rfind("\n", 0, m.start()) + 1)
    end = body.find("\n", m.end())
    return body[start: end if end != -1 else None].strip()[:300]


def click_submit(page) -> bool:
    """Only called after every rule passed: auto mode, or your own yes (Apply tap, Claude). True if the page then
    shows a confirmation, or the form went away."""
    clicked = False
    for name in ("Submit application", "Submit Application", "Submit"):
        try:
            btn = page.get_by_role("button", name=name, exact=False).first
            if btn.is_visible(timeout=1000):
                btn.click()
                clicked = True
                break
        except Exception:
            continue
    if not clicked:
        try:
            page.locator("input[type=submit], button[type=submit]").first.click(timeout=2000)
            clicked = True
        except Exception:
            return False
    page.wait_for_timeout(4000)
    try:
        body = page.inner_text("body", timeout=3000)
    except Exception:
        body = ""
    if CONFIRM.search(body):
        return True
    try:  # the form disappeared or reset
        return page.locator("[data-jh-id]").count() == 0
    except Exception:
        return False
