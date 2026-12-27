"""Paper-trading bot: Bybit candles -> harmonic_trading.lipi -> virtual trades -> Telegram.

Runs on your own computer. It needs no GoCharting alert, no server and no exchange account.
The .lipi file is run by tests/lipi_sim.py, not by GoCharting, so results can differ
slightly from what the chart shows.
"""
import configparser
import json
import os
import secrets
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "telegram_bot")]

import engine  # noqa: E402
from lipi_sim import Run  # noqa: E402
from telegram import SendError, TelegramClient, format_alert  # noqa: E402

HERE = Path(__file__).resolve().parent
MINUTES = {"1": 1, "3": 3, "5": 5, "15": 15, "30": 30, "60": 60, "120": 120, "240": 240}
HISTORY, MAX_BARS = 1500, 6000
NOTIFY = ("completed", "price_confirmed", "failed", "bamm_trigger", "bamm_target",
          "rsibamm_confirmed", "rsibamm_failed", "rsibamm_acceleration")


def load_settings(path):
    ini = configparser.ConfigParser()
    # The example file holds the defaults; settings.ini (if present) overrides it.
    if not ini.read([Path(path).with_name("settings.example.ini"), path], encoding="utf-8-sig"):
        raise SystemExit("settings.example.ini not found")
    s = ini["bot"]
    settings = {
        # On a server the token comes from an environment variable, never from the repository.
        "token": os.environ.get("TELEGRAM_BOT_TOKEN", s.get("token", "")).strip(), "symbol": s.get("symbol", "BTC-USDT-SWAP").strip(),
        "category": s.get("category", "inverse").strip(), "timeframe": s.get("timeframe", "15").strip(),
        "balance": s.getfloat("balance", 1000.0), "send_signals": s.getboolean("send_signals", True),
        "tolerance": s.getfloat("fib_tolerance", 0.03),
        "rules": {"risk_pct": s.getfloat("risk_percent", 1.0), "reward": s.getfloat("reward_to_risk", 2.0),
                  "target_mode": s.get("target_mode", "fib").strip(),
                  "fib_level": s.getfloat("fib_level", 0.5),
                  "leverage": s.getfloat("leverage", 1.0), "stop_atr": s.getfloat("stop_buffer_atr", 0.25),
                  "fee_pct": s.getfloat("fee_percent", 0.06)},
    }
    if ":" not in settings["token"]:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN (server) or token in settings.ini (your computer)")
    if settings["timeframe"] not in MINUTES:
        raise SystemExit("timeframe must be one of " + ", ".join(MINUTES))
    return settings


class Store:
    def __init__(self, path, balance):
        self.path = Path(path)
        if self.path.exists():
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.state = engine.new_state(balance)
        self.state.setdefault("chat", "")
        self.state.setdefault("outbox", [])

    def save(self):
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.state), encoding="utf-8")
        os.replace(temp, self.path)


def state_path():
    """/data survives redeploys on FadeHost; elsewhere keep the file beside the script."""
    folder = Path(os.environ.get("DATA_DIR", "/data"))
    if os.name != "nt" and folder.is_dir() and os.access(folder, os.W_OK):
        return folder / "state.json"
    return HERE / "state.json"


def fetch_candles(settings, since, session=requests, limit=300):
    """All closed candles from `since` (ms), oldest first."""
    minutes = MINUTES[settings["timeframe"]]
    bar = f"{minutes}m" if minutes < 60 else f"{minutes // 60}H"
    limit = min(limit, 300)
    rows, after, source = {}, None, "candles"
    while True:
        params = {"instId": settings["symbol"], "bar": bar, "limit": limit}
        if after:
            params["after"] = after  # candles older than this time
        response = session.get(f"https://www.okx.com/api/v5/market/{source}", params=params, timeout=20)
        status = getattr(response, "status_code", 200)
        if status != 200:
            raise RuntimeError(f"OKX refused the request (HTTP {status})")
        data = response.json()
        if data.get("code") != "0":
            raise RuntimeError(f"OKX: {data.get('msg')}")
        batch = data["data"]  # newest first
        for r in batch:
            start = int(r[0])
            if start >= since and r[8] == "1":  # "1" means the candle is closed
                rows[start] = (float(r[1]), float(r[2]), float(r[3]), float(r[4]), start)
        if batch and int(batch[-1][0]) <= since:
            return [rows[k] for k in sorted(rows)]
        if batch:
            after = int(batch[-1][0])
        if len(batch) < limit:
            if source != "candles":
                return [rows[k] for k in sorted(rows)]
            source, limit = "history-candles", 100  # beyond the recent 1440 candles
        time.sleep(0.12)


def update_candles(settings, cache, since, now, session=requests):
    """Download only what is missing: the history once, then the newest few candles."""
    step = MINUTES[settings["timeframe"]] * 60_000
    start = cache[-1][4] + 1 if cache else since
    limit = min(1000, int((now - start) // step) + 3)
    fresh = fetch_candles(settings, start, session, max(limit, 3))
    return [c for c in cache + fresh if c[4] >= since]


def analyse(settings, candles):
    inputs = {"Fibonacci tolerance (ratio units)": settings["tolerance"],
              "Detection lookback (bars)": 50000}
    run = Run(candles, inputs, symbol=f"OKX:{settings['symbol']}", tf=settings["timeframe"] + "m")
    return run.events()


def when(ms):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))


def open_text(t):
    side = "🟢 شراء (Long)" if t["side"] == 1 else "🔴 بيع (Short)"
    return (f"📥 دخول صفقة افتراضية رقم {t['number']}\n{side} | {t['pattern']}\n"
            f"الدخول: {t['entry']:.1f}\nوقف الخسارة: {t['stop']:.1f}\nالهدف: {t['target']:.1f}\n"
            f"المخاطرة: {t['risk']:.2f}$")


def close_text(t):
    head = "✅ تحقق الهدف" if t["result"] == "target" else "❌ ضرب وقف الخسارة"
    return (f"{head} - الصفقة رقم {t['number']} ({t['pattern']})\n"
            f"الدخول {t['entry']:.1f} ← الخروج {t['exit']:.1f}\n"
            f"النتيجة: {t['pnl']:+.2f}$ (بعد الرسوم)\nالرصيد: {t['balance']:.2f}$")


def backtest(settings, candles, events, days):
    """Replay the last `days` with a fresh account, using the same rules as live trading."""
    since = candles[-1][4] - days * 86_400_000
    by_time = {}
    for e in events:
        by_time.setdefault(candles[e["bar"]][4], []).append(e)

    def simulate(rules):
        state, skipped = engine.new_state(settings["balance"]), 0
        for index, candle in enumerate(candles):
            if candle[4] < since:
                continue
            engine.update_position(state, candle, rules)
            for e in by_time.get(candle[4], []):
                if engine.signal_from(e):
                    trade, _ = engine.open_trade(state, e, candle[3], engine.atr(candles[max(0, index - 14):index + 1]),
                                                 candle[4], rules)
                    skipped += trade is None
        return state, skipped

    rules = settings["rules"]
    level = rules.get("fib_level", 0.5)
    fib, fib_skipped = simulate(dict(rules, target_mode="fib"))
    rr, rr_skipped = simulate(dict(rules, target_mode="rr"))
    covered = (candles[-1][4] - max(since, candles[0][4])) / 86_400_000
    texts = [f"محاكاة آخر {covered:.0f} يوم | {settings['symbol']} | {settings['timeframe']} دقيقة",
             engine.report(fib, fib_skipped, f"الهدف: {level} فيبو"),
             engine.report(rr, rr_skipped, f"للمقارنة - الهدف: {rules['reward']:g} ضعف الوقف")]
    rows = [f"{when(t['closed'])} {'شراء' if t['side'] == 1 else 'بيع'} {t['pattern']} {t['pnl']:+.2f}$"
            for t in fib["trades"][-20:]]
    if rows:
        texts.append(f"آخر الصفقات (هدف {level}):\n" + "\n".join(rows))
    texts.append("⚠️ محاكاة على الماضي: لا تشمل الانزلاق السعري ولا رسوم التمويل، ولا تضمن نتائج المستقبل.")
    return "\n\n".join(texts)[:4000]


def run_backtest(settings, days, session=requests):
    step_ms = MINUTES[settings["timeframe"]] * 60_000
    now = int(time.time() * 1000)
    since = now - days * 86_400_000 - HISTORY * step_ms  # extra history to build patterns
    candles = fetch_candles(settings, since, session)
    if not candles:
        return "لا توجد بيانات من المنصة."
    return backtest(settings, candles, analyse(settings, candles), days)


def step(store, settings, candles, events):
    """Process candles newer than the last run. Returns the messages to send."""
    state, out = store.state, []
    if not candles:
        return out
    first_run = state["last_time"] == 0
    newest = candles[-1][4]
    by_time = {}
    for e in events:
        by_time.setdefault(candles[e["bar"]][4], []).append(e)
    for index, candle in enumerate(candles):
        t = candle[4]
        if t <= state["last_time"] or (first_run and t < newest):
            continue  # history is only used to build patterns, never traded
        closed = engine.update_position(state, candle, settings["rules"])
        if closed:
            out.append(close_text(closed))
        for e in by_time.get(t, []):
            if e["id"] in state["seen"]:
                continue
            state["seen"].append(e["id"])
            if t != newest:
                continue  # signal from a period when the bot was off: too late to act on
            if settings["send_signals"] and e["event"] in NOTIFY and not (
                    e["event"].startswith("bamm") and e.get("category") == "abcd"):
                out.append(format_alert(e["payload"], e))
            if engine.signal_from(e):
                trade, reason = engine.open_trade(state, e, candle[3], engine.atr(candles[:index + 1]),
                                                  t, settings["rules"])
                out.append(open_text(trade) if trade else f"⏭ إشارة دخول لم تُنفّذ: {reason}")
        state["last_time"] = t
    del state["seen"][:-3000]
    return out


def command(text, store):
    state = store.state
    word = text.split()[0].split("@")[0].lower()
    if word in ("/balance", "/status", "/start"):
        last = f"\nآخر شمعة محللة: {when(state['last_time'])}" if state["last_time"] else ""
        return engine.summary(state) + (" \n⏸ الدخول متوقف مؤقتاً" if state["paused"] else "") + last
    if word == "/trades":
        rows = [f"{t['number']}. {'شراء' if t['side'] == 1 else 'بيع'} {t['pattern']} | {when(t['closed'])} | "
                f"{t['pnl']:+.2f}$" for t in state["trades"][-15:]]
        return "\n".join(rows) or "لا توجد صفقات مغلقة بعد."
    if word == "/pause":
        state["paused"] = True
        return "⏸ لن يدخل صفقات جديدة. الصفقة المفتوحة تبقى تحت المتابعة."
    if word == "/resume":
        state["paused"] = False
        return "▶️ عاد الدخول في الصفقات."
    return "/backtest محاكاة آخر 30 يوم\n/balance الرصيد\n/trades آخر الصفقات\n/pause إيقاف الدخول\n/resume استئناف"


def handle_updates(client, store, code, offset, settings=None):
    params = {"timeout": 10}  # long polling: Telegram holds the request until a message arrives
    if offset:
        params["offset"] = offset
    for update in client.call("getUpdates", http_timeout=25, **params):
        offset = update["update_id"] + 1
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        chat = str((message.get("chat") or {}).get("id", ""))
        if not text or not chat:
            continue
        if not store.state["chat"]:
            # Only someone who can see this computer's screen can claim the bot.
            if text.split() == ["/link", code]:
                store.state["chat"] = chat
                client.send_message(chat, "✅ تم الربط.\n" + engine.summary(store.state))
        elif chat == store.state["chat"]:
            words = text.split()
            if words[0].split("@")[0].lower() == "/backtest":
                days = int(words[1]) if len(words) > 1 and words[1].isdigit() else 30
                client.send_message(chat, "⏳ أحمّل البيانات وأشغّل المحاكاة، انتظر دقيقة...")
                try:
                    result = run_backtest(settings, min(max(days, 1), 60))
                except (requests.RequestException, RuntimeError, ValueError) as error:
                    result = f"تعذّرت المحاكاة: {error if isinstance(error, RuntimeError) else type(error).__name__}"
                client.send_message(chat, result)
            else:
                client.send_message(chat, command(text, store))
        store.save()
    return offset


def flush(client, store):
    while store.state["chat"] and store.state["outbox"]:
        client.send_message(store.state["chat"], store.state["outbox"][0])
        store.state["outbox"].pop(0)
        store.save()


def main():
    settings = load_settings(HERE / "settings.ini")
    store = Store(state_path(), settings["balance"])
    if os.environ.get("TELEGRAM_CHAT_ID"):
        store.state["chat"] = os.environ["TELEGRAM_CHAT_ID"].strip()
    client = TelegramClient(settings["token"])
    code = f"{secrets.randbelow(900000) + 100000}"
    if not store.state["chat"]:
        print(f"Open your bot in Telegram and send:  /link {code}", flush=True)
    print("Running. Press Ctrl+C to stop.", flush=True)
    step_ms = MINUTES[settings["timeframe"]] * 60_000
    offset, next_check, candles = None, 0.0, []
    while True:
        try:
            # Ask the exchange only once the next candle should have closed.
            due = not candles or time.time() * 1000 >= candles[-1][4] + 2 * step_ms
            if due and time.time() >= next_check:
                now = int(time.time() * 1000)
                anchor = store.state["anchor"]
                if not anchor or (now - anchor) // step_ms > MAX_BARS:
                    anchor = store.state["anchor"] = now - HISTORY * step_ms
                    candles = []
                candles = update_candles(settings, candles, anchor, now)
                if candles and candles[-1][4] > store.state["last_time"]:
                    store.state["outbox"] += step(store, settings, candles, analyse(settings, candles))
                    store.save()
                    print(f"{when(candles[-1][4])} checked, close {candles[-1][3]}, "
                          f"balance {store.state['balance']:.2f}", flush=True)
                next_check = time.time() + 20
            flush(client, store)
            offset = handle_updates(client, store, code, offset, settings)
            time.sleep(1)
        except (requests.RequestException, SendError, RuntimeError, ValueError) as error:
            # Request errors can contain the token in the URL: print the type only.
            detail = str(error) if isinstance(error, (SendError, RuntimeError)) else type(error).__name__
            print("Temporary problem:", detail, flush=True)
            time.sleep(15)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped.")
