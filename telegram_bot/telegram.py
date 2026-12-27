"""Telegram Bot API client, delivery worker, message formatting and commands."""
import logging
import time

import requests

from database import CATEGORIES

log = logging.getLogger("harmonic.telegram")
LINE = "━━━━━━━━━━━━━━━━━━"
MAX_ATTEMPTS = 8


class SendError(Exception):
    def __init__(self, reason, retry=True, retry_after=None):
        super().__init__(reason)
        self.retry, self.retry_after = retry, retry_after


class TelegramClient:
    def __init__(self, token, session=None):
        self._token = token
        self.session = session or requests.Session()

    def call(self, method, http_timeout=15, **params):
        try:
            response = self.session.post(f"https://api.telegram.org/bot{self._token}/{method}",
                                         json=params, timeout=http_timeout)
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            # Exception text can contain the URL, which holds the token. Log the type only.
            raise SendError(f"network error ({type(exc).__name__})") from None
        if data.get("ok"):
            return data.get("result")
        code = data.get("error_code", response.status_code)
        retry_after = (data.get("parameters") or {}).get("retry_after")
        raise SendError(f"Telegram error {code}", retry=code == 429 or code >= 500, retry_after=retry_after)

    def send_message(self, chat_id, text):
        return self.call("sendMessage", chat_id=chat_id, text=text[:4096], disable_web_page_preview=True)


def deliver_pending(db, client, now=None):
    """Send what is due. Temporary failures back off exponentially, up to MAX_ATTEMPTS."""
    now = time.time() if now is None else now
    for delivery_id, chat_id, text, attempts in db.due(now):
        attempts += 1
        try:
            client.send_message(chat_id, text)
        except SendError as err:
            if err.retry and attempts < MAX_ATTEMPTS:
                wait = err.retry_after or min(2 ** attempts, 300)
                db.mark(delivery_id, "pending", attempts, now + wait)
            else:
                db.mark(delivery_id, "failed", attempts)
            log.warning("delivery %s attempt %s: %s", delivery_id, attempts, err)
        else:
            db.mark(delivery_id, "sent", attempts)


# --------------------------------------------------------------------------- formatting
def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return f"{value:.8f}".rstrip("0").rstrip(".")


def format_alert(envelope, event):
    """Build the message from the fields that are present. Nothing is filled in."""
    lines = ["🔔 HARMONIC TRADING ALERT", "", LINE, ""]

    def field(label, value):
        if value not in (None, ""):
            lines.append(f"{label}: {value}")

    field("🪙 Symbol", envelope.get("symbol"))
    field("⏱ Timeframe", envelope.get("timeframe"))
    field("📊 Trend", event.get("trend"))
    lines.append("")
    name = " ".join(x for x in (event.get("direction"), event.get("pattern")) if x)
    field("🎯 Pattern", name or "Not provided")
    field("📍 Status", event.get("status") or str(event.get("event", "")).replace("_", " ").title())
    if envelope.get("static"):
        lines += ["", "Static fallback alert: symbol, prices and ratios were not sent."]

    ratios = event.get("ratios")
    if ratios:
        lines += ["", LINE, "", "FIBONACCI STRUCTURE", ""]
        lines += [f"• {part.strip()}" for part in str(ratios).split(",")]

    low, high = _number(event.get("prz_low")), _number(event.get("prz_high"))
    if low and high:
        lines += ["", "📍 PRZ:", f"Lower: {low}", f"Upper: {high}"]

    levels = [("RSI trigger level", "trigger_level"), ("Confirmation level", "confirmation_level"),
              ("Invalidation level", "stop_level"), ("Extension", "extension"), ("RSI", "rsi"),
              ("Target", "target")]
    shown = [f"{label}: {_number(event.get(key))}" for label, key in levels if _number(event.get(key))]
    close = _number(envelope.get("close"))
    if close:
        shown.append(f"Close at alert: {close}")
    if shown:
        lines += ["", *shown]

    lines += ["", LINE, ""]
    if event.get("rsi_bamm") not in (None, "", "n/a"):
        lines.append(f"RSI BAMM: {event['rsi_bamm']}")
    if isinstance(event.get("bamm"), bool):
        lines.append(f"BAMM: {'Active' if event['bamm'] else 'Inactive'}")
    if "confirmed" in event:
        lines.append(f"Confirmation: {'Confirmed' if event['confirmed'] else 'Not confirmed'}")
    if _number(event.get("score")):
        lines.append(f"Confluence score: {_number(event['score'])}/100 (not a win probability)")
        if event.get("factors"):
            lines.append(f"Factors: {event['factors']}")
    lines += ["", "⚠️ Signal is a technical setup, not a guaranteed reversal."]
    url = str(envelope.get("url") or "")
    if url.startswith(("https://", "http://")):
        lines += ["", f"Chart: {url}"]
    return "\n".join(lines)[:4096]


def category_of(event):
    return "rsibamm" if str(event.get("event", "")).startswith("rsibamm") else event.get("category")


def passes(db, event):
    """Apply the administrator's notification preferences."""
    kind = str(event.get("event", ""))
    direction = event.get("direction")
    if direction == "Bullish" and not db.get("bullish"):
        return False
    if direction == "Bearish" and not db.get("bearish"):
        return False
    category = category_of(event)
    if category in CATEGORIES and not db.get(f"category:{category}"):
        return False
    if kind.startswith("rsibamm") and not db.get("rsibamm"):
        return False
    if kind.startswith("bamm") and not db.get("bamm"):
        return False
    if kind in ("developing", "approaching", "rsibamm_trigger") and not db.get("developing"):
        return False
    if db.get("confirmed_only") and not event.get("confirmed"):
        return False
    minimum = db.get("min_score")
    return not minimum or (event.get("score") or 0) >= minimum


# --------------------------------------------------------------------------- commands
HELP = """Commands
/status - server and delivery status
/subscribe - receive alerts in this chat (admin)
/unsubscribe - stop alerts in this chat
/settings - notification preferences
/patterns - enabled pattern categories
/test - send a test notification (admin)
/last - most recent signal
/stats - alerts by pattern and timeframe

Admin only
/addchat <chat_id>   /removechat <chat_id>   /recipients
/set <bullish|bearish|rsibamm|bamm|developing|confirmed_only> <on|off>
/set min_score <0-100>
/category <name> <on|off>"""

TOGGLES = ("bullish", "bearish", "rsibamm", "bamm", "developing", "confirmed_only")


class Commands:
    def __init__(self, db, settings, client):
        self.db, self.settings, self.client = db, settings, client
        self.started = time.time()

    def handle_update(self, update):
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        if not text.startswith("/"):
            return
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        user_id = str((message.get("from") or {}).get("id", ""))
        reply = self.reply(text, chat_id, user_id, chat.get("type"))
        if reply:
            try:
                self.client.send_message(chat_id, reply)
            except SendError as err:
                log.warning("command reply failed: %s", err)

    def reply(self, text, chat_id, user_id, chat_type="private"):
        word, *args = text.split()
        command = word.split("@")[0].lower()
        admin = user_id in self.settings.admin_ids
        member = admin or chat_id in self.db.subscribers()
        if command == "/start":
            return ("Harmonic Trading alert bot.\n"
                    f"This chat id: {chat_id}\nYour user id: {user_id}\n"
                    "An administrator can enable alerts here with /subscribe.\nSee /help.")
        if command == "/help":
            return HELP
        if command == "/unsubscribe":
            if not admin and chat_type != "private":
                return "Only an administrator can do that."
            self.db.unsubscribe(chat_id)
            return "This chat will no longer receive alerts."
        if command in ("/status", "/settings", "/patterns", "/last", "/stats"):
            if not member:
                return "This chat is not subscribed."
            return getattr(self, "_" + command[1:])(chat_id)
        if command in ("/subscribe", "/test", "/addchat", "/removechat", "/recipients", "/set", "/category"):
            if not admin:
                return "Only an administrator can do that."
            return getattr(self, "_" + command[1:])(chat_id, *args[:2])
        return "Unknown command. See /help."

    def _status(self, chat_id):
        counts = self.db.counts()
        return ("Webhook server: running\n"
                f"Uptime: {int(time.time() - self.started)} s\n"
                f"Subscribed chats: {len(self.db.subscribers())}\n"
                f"Deliveries: {counts.get('sent', 0)} sent, {counts.get('pending', 0)} pending, "
                f"{counts.get('failed', 0)} failed")

    def _settings(self, chat_id):
        rows = [f"{k}: {'on' if self.db.get(k) else 'off'}" for k in TOGGLES]
        return "\n".join(["Notification preferences (all chats)", *rows, f"min_score: {self.db.get('min_score')}"])

    def _patterns(self, chat_id):
        return "\n".join(f"{name}: {'on' if self.db.get('category:' + name) else 'off'}" for name in CATEGORIES)

    def _last(self, chat_id):
        return self.db.last() or "No signal received yet."

    def _stats(self, chat_id):
        rows = self.db.stats()
        return "\n".join(f"{p} [{t}]: {n}" for p, t, n in rows) if rows else "No alerts received yet."

    def _subscribe(self, chat_id, *args):
        self.db.subscribe(chat_id)
        return "This chat is subscribed."

    def _test(self, chat_id, *args):
        return "✅ Test notification: the bot can send to this chat."

    def _addchat(self, chat_id, *args):
        if not args or not (args[0].lstrip("-").isdigit() or args[0].startswith("@")):
            return "Usage: /addchat <chat_id or @channel>"
        self.db.subscribe(args[0])
        return f"Added {args[0]}."

    def _removechat(self, chat_id, *args):
        if not args:
            return "Usage: /removechat <chat_id>"
        self.db.unsubscribe(args[0])
        return f"Removed {args[0]}."

    def _recipients(self, chat_id, *args):
        return "\n".join(self.db.subscribers()) or "No recipients."

    def _set(self, chat_id, *args):
        if len(args) == 2 and args[0] == "min_score" and args[1].isdigit() and int(args[1]) <= 100:
            self.db.set("min_score", int(args[1]))
        elif len(args) == 2 and args[0] in TOGGLES and args[1] in ("on", "off"):
            self.db.set(args[0], args[1] == "on")
        else:
            return "Usage: /set <name> <on|off>  or  /set min_score <0-100>"
        return f"{args[0]} set to {args[1]}."

    def _category(self, chat_id, *args):
        if len(args) != 2 or args[0] not in CATEGORIES or args[1] not in ("on", "off"):
            return "Usage: /category <" + "|".join(CATEGORIES) + "> <on|off>"
        self.db.set("category:" + args[0], args[1] == "on")
        return f"{args[0]} set to {args[1]}."


def poll_commands(client, commands, stop):
    """Long polling, so commands need no second public endpoint."""
    offset = None
    while not stop.is_set():
        try:
            params = {"timeout": 30, "allowed_updates": ["message"]}
            if offset is not None:
                params["offset"] = offset
            for update in client.call("getUpdates", http_timeout=40, **params):
                offset = update["update_id"] + 1
                try:
                    commands.handle_update(update)
                except Exception as exc:  # one bad update must not stop the bot
                    log.error("command handling failed: %s", type(exc).__name__)
        except SendError as err:
            log.warning("getUpdates: %s", err)
            stop.wait(err.retry_after or 5)
