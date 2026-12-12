"""Approve applications from your phone, through your own Telegram bot. Free.

Each person who runs Scout links their own Telegram once (Settings, step 8):

  1. In Telegram, open @BotFather, send /newbot, and copy the token it gives you.
  2. Paste the token in Settings. It's saved only in your config.yaml (never committed).
  3. Press "Link my Telegram", open the link Scout shows on your phone and press Start.
     Scout saves that chat as yours. Taps from any other chat are ignored.

Scout asks Telegram for new taps (long polling), so nothing on your computer is
opened to the internet and there's no Scout server in between. It only works
while Scout is running on your computer.

The message shows the job, the score, what was filled and anything to check,
with buttons: Apply, Skip, Show cover letter. Values from your profile and
answers to salary, visa or demographic questions aren't written into the
message, only where they came from, because messages pass through Telegram.
"""

from __future__ import annotations

import html
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx

from . import approvals, db

log = logging.getLogger(__name__)

API = "https://api.telegram.org"
POLL_SECONDS = 25
PAIR_MINUTES = 15
MAX_TEXT = 3900          # Telegram's limit is 4096


class TelegramError(RuntimeError):
    pass


def settings(cfg: dict) -> dict:
    t = cfg.get("telegram") or {}
    return {"token": (t.get("bot_token") or "").strip() or None,
            "chat_id": str(t.get("chat_id")).strip() if t.get("chat_id") not in (None, "") else None}


def linked(cfg: dict) -> bool:
    s = settings(cfg)
    return bool(s["token"] and s["chat_id"])


class Telegram:
    """A tiny Bot API client. The token is never written to logs or errors."""

    def __init__(self, token: str, client: httpx.Client | None = None):
        if not token:
            raise TelegramError("no bot token")
        self.token = token
        self.client = client or httpx.Client(timeout=POLL_SECONDS + 15)
        logging.getLogger("httpx").setLevel(logging.WARNING)   # httpx logs URLs, which hold the token

    def _redact(self, text: str) -> str:
        return str(text).replace(self.token, "<token>")

    def call(self, method: str, **params):
        try:
            r = self.client.post(f"{API}/bot{self.token}/{method}", json=params)
            data = r.json()
        except Exception as e:
            raise TelegramError(self._redact(f"couldn't reach Telegram: {e}")) from None
        if not data.get("ok"):
            raise TelegramError(self._redact(data.get("description") or f"Telegram said no ({r.status_code})"))
        return data.get("result")

    def me(self) -> dict:
        return self.call("getMe")

    def send(self, chat_id, text: str, buttons: list[list[dict]] | None = None) -> int:
        params = {"chat_id": chat_id, "text": text[:MAX_TEXT], "parse_mode": "HTML",
                  "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendMessage", **params)["message_id"]

    def edit(self, chat_id, message_id, text: str, buttons: list[list[dict]] | None = None) -> None:
        params = {"chat_id": chat_id, "message_id": int(message_id), "text": text[:MAX_TEXT],
                  "parse_mode": "HTML", "disable_web_page_preview": True,
                  "reply_markup": {"inline_keyboard": buttons or []}}
        try:
            self.call("editMessageText", **params)
        except TelegramError as e:  # e.g. "message is not modified"
            log.info("telegram edit: %s", e)

    def answer_tap(self, callback_id: str, text: str = "") -> None:
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:190])
        except TelegramError as e:
            log.info("telegram answer: %s", e)

    def updates(self, offset: int | None, timeout: int = POLL_SECONDS) -> list[dict]:
        params = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", **params) or []


def client_for(cfg: dict, client: httpx.Client | None = None) -> Telegram | None:
    s = settings(cfg)
    return Telegram(s["token"], client) if s["token"] else None


# ---------- messages ----------

def _e(s) -> str:
    return html.escape(str(s or ""), quote=False)


def request_text(conn, row) -> str:
    s = approvals.summary_lines(conn, row)
    head = f"<b>{_e(s['title'])}</b> at <b>{_e(s['company'])}</b>"
    if s["score"] is not None:
        head += f"\nScore {s['score']:.0f}"
    lines = [head, "", "Scout tailored your resume and filled the form. Nothing is sent until you tap Apply."]
    if s["filled"]:
        lines += ["", "<b>Filled</b>"] + [f"• {_e(x)}" for x in s["filled"][:25]]
        if len(s["filled"]) > 25:
            lines.append(f"• and {len(s['filled']) - 25} more")
    if s["check"]:
        lines += ["", "<b>Check these</b>"] + [f"• {_e(x)}" for x in s["check"][:15]]
    if s["empty_optional"]:
        lines += ["", "Left empty: " + _e(", ".join(s["empty_optional"][:8]))]
    if s["url"]:
        lines += ["", f'<a href="{_e(s["url"])}">Job posting</a>']
    exp = row["expires_at"][:16].replace("T", " ")
    lines += ["", f"<i>Request {row['id']} · open until {exp} UTC</i>"]
    return "\n".join(lines)


def buttons(row) -> list[list[dict]]:
    n = f"{row['id']}:{row['nonce']}"
    return [[{"text": "Apply", "callback_data": f"a:{n}"}, {"text": "Skip", "callback_data": f"s:{n}"}],
            [{"text": "Show cover letter", "callback_data": f"c:{n}"}]]


def ask(conn, cfg: dict, approval_id: int, tg: Telegram | None = None) -> bool:
    """Send one approval request to your phone. False if Telegram isn't linked or failed."""
    if not linked(cfg):
        return False
    tg = tg or client_for(cfg)
    row = approvals.get(conn, approval_id)
    try:
        mid = tg.send(settings(cfg)["chat_id"], request_text(conn, row), buttons(row))
        approvals.set_message(conn, row["id"], mid)
        return True
    except TelegramError as e:
        log.warning("couldn't send the request to Telegram: %s", e)
        return False


def say(cfg: dict, text: str, tg: Telegram | None = None) -> bool:
    """A plain note to your phone (auto mode sent something, a daily summary)."""
    if not linked(cfg):
        return False
    try:
        (tg or client_for(cfg)).send(settings(cfg)["chat_id"], text)
        return True
    except TelegramError as e:
        log.warning("couldn't send to Telegram: %s", e)
        return False


# ---------- linking your phone ----------

def start_pairing(conn, cfg: dict, tg: Telegram | None = None) -> dict:
    """A one-time link for your phone. Returns {"link", "code", "bot"}."""
    tg = tg or client_for(cfg)
    if tg is None:
        raise TelegramError("paste your bot token first")
    me = tg.me()
    code = secrets.token_hex(4)
    until = datetime.now(timezone.utc) + timedelta(minutes=PAIR_MINUTES)
    db.kv_set(conn, "telegram_pair", f"{code}|{until.isoformat(timespec='seconds')}")
    user = me.get("username") or ""
    return {"code": code, "bot": user, "link": f"https://t.me/{user}?start={code}" if user else None,
            "minutes": PAIR_MINUTES}


def _pair_code(conn) -> str | None:
    v = db.kv_get(conn, "telegram_pair")
    if not v or "|" not in v:
        return None
    code, until = v.split("|", 1)
    return code if until > datetime.now(timezone.utc).isoformat(timespec="seconds") else None


# ---------- reading your taps ----------

def handle(conn, cfg: dict, update: dict, tg: Telegram, *, save_chat, run_apply) -> str | None:
    """One update from Telegram. Returns what happened (for tests and logs).

    save_chat(chat_id): store the linked chat in config.yaml.
    run_apply(approval_id, nonce, on_done): send the application (in the background)."""
    mine = settings(cfg)["chat_id"]
    if "message" in update:
        m = update["message"]
        chat = m.get("chat") or {}
        text = (m.get("text") or "").strip()
        code = _pair_code(conn)
        if code and chat.get("type") == "private" and text in (f"/start {code}", code):
            save_chat(str(chat["id"]))
            db.kv_set(conn, "telegram_pair", None)
            tg.send(chat["id"], "Linked. Scout will send you jobs to approve here. Nothing is sent until you tap Apply.")
            return "linked"
        if mine is None or str(chat.get("id")) != mine:
            return "ignored"          # not your chat: no reply at all
        if text.startswith("/summary"):
            from . import auto
            tg.send(mine, _e(auto.summary_text(auto.summary(conn))))
            return "summary"
        if text.startswith("/pending"):
            rows = approvals.pending(conn)
            tg.send(mine, "\n".join(f"{r['id']}: {_e(r['title'])} at {_e(r['company'])}" for r in rows)
                    or "Nothing waiting.")
            return "pending"
        tg.send(mine, "Scout sends you jobs to approve here. /pending lists open requests, /summary shows the last 24 hours.")
        return "help"

    if "callback_query" in update:
        q = update["callback_query"]
        msg = q.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id"))
        if mine is None or chat_id != mine or str((q.get("from") or {}).get("id")) != mine:
            tg.answer_tap(q["id"], "")
            return "ignored"
        try:
            action, aid, nonce = str(q.get("data") or "").split(":", 2)
            aid = int(aid)
        except ValueError:
            tg.answer_tap(q["id"], "That button doesn't work any more.")
            return "bad"
        row = approvals.get(conn, aid)
        if action == "c":
            text = approvals.cover_text(conn, row) if row and row["nonce"] == nonce else None
            tg.answer_tap(q["id"])
            tg.send(mine, _e(text) if text else "No cover letter for this one.")
            return "cover"
        if action == "s":
            out = approvals.skip(conn, aid, nonce, via="telegram")
            tg.answer_tap(q["id"], out["message"])
            if out["state"] == "skipped" and row is not None:
                tg.edit(mine, msg.get("message_id"), request_text(conn, approvals.get(conn, aid)) + "\n\n<b>Skipped.</b>")
            return "skip:" + out["state"]
        if action == "a":
            if row is None or row["state"] != "pending" or row["nonce"] != nonce:
                tg.answer_tap(q["id"], "Already handled or out of date.")
                return "apply:refused"
            tg.answer_tap(q["id"], "Sending. Scout will tell you here when it's done.")
            base = request_text(conn, row)
            tg.edit(mine, msg.get("message_id"), base + "\n\n<b>Sending…</b>")

            def done(out):
                tg.edit(mine, msg.get("message_id"), base + f"\n\n<b>{_e(out['message'])}</b>")

            run_apply(aid, nonce, done)
            return "apply:started"
    return None


class Poller(threading.Thread):
    """Runs inside the dashboard server: waits for your taps and sends approved applications,
    one at a time. Reloads settings every loop, so linking or unlinking needs no restart."""

    def __init__(self, load_cfg, save_chat, ollama_for=None, browser_lock: threading.Lock | None = None):
        super().__init__(daemon=True, name="scout-telegram")
        self.load_cfg, self.save_chat, self.ollama_for = load_cfg, save_chat, ollama_for
        self.stop = threading.Event()
        self.browser_lock = browser_lock or threading.Lock()
        self._token = None
        self._tg: Telegram | None = None

    def run_apply(self, aid: int, nonce: str, on_done) -> None:
        def work():
            with self.browser_lock:     # one browser at a time
                cfg = self.load_cfg()
                conn = db.connect(cfg["database"])
                ollama = self.ollama_for(cfg) if self.ollama_for else None
                out = approvals.apply(conn, cfg, aid, nonce, via="telegram", ollama=ollama)
            try:
                on_done(out)
            except Exception as e:
                log.warning("telegram: couldn't report the result: %s", e)
        threading.Thread(target=work, daemon=True).start()

    def once(self) -> int:
        cfg = self.load_cfg()
        token = settings(cfg)["token"]
        if not token:
            self._tg = None
            return 0
        if token != self._token:
            self._token, self._tg = token, Telegram(token)
        conn = db.connect(cfg["database"])
        offset = db.kv_get(conn, "telegram_offset")
        ups = self._tg.updates(int(offset) if offset else None)
        for u in ups:
            db.kv_set(conn, "telegram_offset", str(u["update_id"] + 1))
            try:
                handle(conn, cfg, u, self._tg, save_chat=self.save_chat, run_apply=self.run_apply)
            except Exception as e:
                log.warning("telegram: couldn't handle an update: %s", e)
            cfg = self.load_cfg()   # a pairing may have just saved your chat
        return len(ups)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                if not settings(self.load_cfg())["token"]:
                    self.stop.wait(10)
                    continue
                self.once()
            except TelegramError as e:
                log.warning("telegram: %s", e)
                self.stop.wait(30)
            except Exception as e:
                log.warning("telegram poller: %s", e)
                self.stop.wait(30)
            time.sleep(0.2)
