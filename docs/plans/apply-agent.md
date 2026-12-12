# Plan: the apply agent ("Apply for me")

Approved by the maintainer on 2026-12-12. Built in the same week; see the
"Status" section at the end for what is and isn't verified yet.

## What it does

For each new match at or above your score, Scout tailors your resume, writes a
cover letter from it, fills the application in a hidden browser, and then
either asks you first or sends it by itself, depending on one setting.

| Setting (`auto.mode`) | What happens |
| --- | --- |
| `off` (default) | Scout finds and scores jobs; you apply yourself from the dashboard. |
| `ask` ("Ask me first") | Scout fills the form, then sends you a summary and waits. Nothing is submitted until you press **Apply**. |
| `auto` ("Auto-apply") | Scout submits by itself only when every safety rule passes, and tells you afterwards. If the only problem is a field to check or a salary/visa question, it asks you first instead. |

Settings that go with it: `auto.min_score` (default 85), `auto.daily_cap`
(default 10 a day; counts requests in ask mode, sends in auto mode),
`auto.ask_hours` (default 48; no answer by then moves the job to To do),
`cover_letter.enabled` (default on).

## Always handed to you, never worked around

These go to the **To do** page with the reason, in every mode:

- a login or account wall (the form showed no fields),
- a CAPTCHA or bot check (Scout never tries to get around one),
- a box asking you to certify or agree to something,
- required fields Scout couldn't fill,
- a form that didn't open.

A tap on your phone can't cover these, because you can't see the page.

## Tailoring and the cover letter

Both come only from your real resume (`tailor.py`, `cover.py`). Every sentence
the local model writes is checked: a skill that isn't on your resume, or a
number that isn't on your resume or in the job title, gets the sentence
dropped. If too little is left, the cover letter falls back to a plain letter
built from your resume's summary and first bullets. Files go in the job's
folder: `cover_letter.txt`, `cover_letter_checks.md` (what was dropped and why)
and a PDF. A form box labelled "cover letter" gets the letter's text; a cover
letter upload gets the PDF.

## The review stop

When a form is filled in ask mode, Scout saves an approval: every field, its
value, where it came from (your profile, a saved answer, the model, the cover
letter) and a fingerprint of the form's questions. Then it closes the browser.

You see the request on the **To do** page ("Ready for your yes"), and on
Telegram if you linked it. The summary shows the job, the score, what was
filled and from where, and what to check. Values from your profile and your
answers to salary, visa and demographic questions aren't written into the
message, only where they came from.

When you press **Apply**, Scout opens the form again and compares its questions
with the fingerprint. If the site added, removed or changed a question, it
doesn't submit and moves the job to To do. Otherwise it puts back the exact
answers you approved (so a model that words a draft differently the second
time doesn't matter), checks the hard stops again, submits, and keeps the
site's confirmation sentence and a screenshot. **Skip** hides the job, which
also teaches the score.

Each request has a random code (nonce) and expires. Old buttons, a second tap
and taps from anyone else do nothing.

## Notification channel: Telegram (free)

Compared on 2026-12-12:

| Option | Cost | Buttons to approve | Setup | Verdict |
| --- | --- | --- | --- | --- |
| Telegram bot | Free | Yes (inline buttons) | Make a bot in @BotFather, paste the token, press Start once | **Chosen** |
| Email (Gmail app password) | Free | No; reply parsing needed | Needs 2-Step Verification and an app password, which Google says aren't recommended | Backup only |
| SMS (Twilio) | Paid per message, plus a number and US carrier registration | No | Account, number, registration | Not free |
| ntfy.sh | Free | Buttons can't reach a computer at home | Public topic name acts as the password | Not safe enough |
| Email-to-text gateways | Free | No | Being shut down by carriers (AT&T ended it in 2025) | Not reliable |

Scout talks to Telegram by asking for new taps (long polling), so nothing on
your computer is opened to the internet and there's no Scout server in the
middle. It only works while Scout is running.

### Linking Telegram: each person sets up their own

Scout is open source and everyone runs their own copy, so there's no shared
bot. Each person makes their own, once:

1. In Telegram, open **@BotFather**, send `/newbot`, pick any name, and copy the
   token it gives you.
2. In Scout, open **Settings**, step 8 ("Approve from your phone"), and paste the
   token. It's saved only in your own `config.yaml` (gitignored), never on GitHub.
3. Press **Link my phone**. Scout shows a one-time link
   (`https://t.me/<your bot>?start=<code>`, good for 15 minutes). Open it on your
   phone and press **Start**.
4. Scout saves that chat as yours. Taps from any other chat are ignored.
5. **Send a test** checks it works. **Unlink** stops messages; "Forget the token"
   removes the bot from Scout.

No password and no account beyond your Telegram. Without a terminal window:
`python -m jobhunt telegram pair` does the same from the command line.

Telegram is optional: every request also shows on the To do page.

## The log

Every application records how it was sent (`you`, `dashboard`, `phone`,
`claude`, `cli`, `auto`), when, the site's confirmation sentence and a
screenshot path (`applications.how`, `.confirmation`, `.screenshot`). Every
request and your answer stay in the `approvals` table. See it on the To do page
("Sent"), with `python -m jobhunt log`, or the `application_log` MCP tool.

## How it fits "Learn from my choices"

- Skip hides the job by you, so it counts as a "not for me" label.
- Apply marks it applied by you, a "good" label.
- Auto-apply's own sends never become labels (same as before).
- The To do page and `python -m jobhunt progress` show how often you said
  Apply in each score range (90+, 80-89, 70-79, below 70). If you skip most of
  a range, raise your score.

## Where it lives in the code

- `jobhunt/approvals.py`: modes, hard stops, the approval record, fingerprint,
  Apply and Skip, summaries, the Apply rate by score.
- `jobhunt/telegram.py`: the bot client, pairing, the request message and
  buttons, and the poller that runs inside the dashboard server.
- `jobhunt/cover.py`: the cover letter and its checks.
- `jobhunt/auto.py`: the pass after each search, for all three modes.
- `jobhunt/server.py`: To do page, `/approvals/<id>/apply|skip`, `/telegram/*`.
- CLI: `approvals [--apply ID | --skip ID]`, `log`, `telegram pair|test|unlink`.
- MCP: `list_approvals`, `answer_approval` (apply needs `user_confirmed=true`),
  `application_log`; `update_settings` takes `auto.mode`, `auto.ask_hours`,
  `cover_letter.enabled` (never the bot token).

## Status

- Tested with fake forms and a fake Telegram (`tests/test_approvals.py`).
- Not yet verified: a real Telegram bot on a phone, and the second-visit
  refill and Submit on live Greenhouse, Lever and Ashby forms. Try it first in
  "Ask me first" with one job you'd apply to anyway.
