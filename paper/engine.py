"""Virtual (paper) account. No real orders are ever sent.

The entry, stop, target and sizing rules here are simple implementation choices.
They are NOT taken from Carney's book and have not been shown to be profitable.
"""


def new_state(balance):
    return {"start": balance, "balance": balance, "position": None, "trades": [],
            "seen": [], "last_time": 0, "paused": False, "anchor": 0}


def atr(candles, length=14):
    """candles: (open, high, low, close, time_ms)."""
    part = candles[-(length + 1):]
    ranges = [max(c[1] - c[2], abs(c[1] - p[3]), abs(c[2] - p[3])) for p, c in zip(part, part[1:])]
    return sum(ranges) / len(ranges) if ranges else 0.0


def signal_from(event):
    """Return (side, stop_base) for an event that may open a trade, else None."""
    side = {"Bullish": 1, "Bearish": -1}.get(event.get("direction"))
    if side is None:
        return None
    kind = event.get("event")
    if kind == "price_confirmed":
        base = event.get("prz_low") if side == 1 else event.get("prz_high")
    elif kind == "rsibamm_confirmed" and "with harmonic pattern" in str(event.get("status")):
        base = event.get("stop_level")
    else:
        return None
    return None if base is None else (side, float(base))


def open_trade(state, event, price, atr_value, when, rules):
    """Open a position. Returns (trade, None) or (None, reason it was skipped)."""
    found = signal_from(event)
    if not found:
        return None, "not an entry signal"
    if state["paused"]:
        return None, "paused"
    if state["position"]:
        return None, "a trade is already open"
    side, base = found
    stop = base - side * rules["stop_atr"] * atr_value
    distance = side * (price - stop)
    if distance <= 0:
        return None, "price is already beyond the stop"
    if state["balance"] <= 0:
        return None, "no virtual balance left"
    # Size from the risk, never using more than balance x leverage.
    if rules.get("target_mode") == "fib":
        # Retracement of the last leg of the pattern: from D back toward C.
        c, d = event.get("c"), event.get("d")
        if c is None or d is None:
            return None, "no C/D points for a Fibonacci target"
        target = d + rules["fib_level"] * (c - d)
        if side * (target - price) <= 0:
            return None, "price already passed the target"
    else:
        target = price + side * rules["reward"] * distance
    qty = min(state["balance"] * rules["risk_pct"] / 100 / distance,
              state["balance"] * rules["leverage"] / price)
    trade = {"number": len(state["trades"]) + 1, "side": side, "entry": price, "stop": stop,
             "target": target, "qty": qty, "opened": when,
             "pattern": str(event.get("pattern")), "risk": qty * distance}
    state["position"] = trade
    return trade, None


def update_position(state, candle, rules):
    """Apply one later closed candle. Returns the closed trade, if it closed."""
    trade = state["position"]
    if not trade or candle[4] <= trade["opened"]:
        return None
    opened, high, low = candle[0], candle[1], candle[2]
    side = trade["side"]
    worst, best = (low, high) if side == 1 else (high, low)
    # If one candle touches both levels the order is unknown: count it as a stop.
    if side * (worst - trade["stop"]) <= 0:
        price = opened if side * (opened - trade["stop"]) < 0 else trade["stop"]  # gap
        result = "stop"
    elif side * (best - trade["target"]) >= 0:
        price, result = trade["target"], "target"
    else:
        return None
    fees = (trade["entry"] + price) * trade["qty"] * rules["fee_pct"] / 100
    pnl = side * (price - trade["entry"]) * trade["qty"] - fees
    state["balance"] += pnl
    closed = dict(trade, exit=price, result=result, pnl=pnl, fees=fees, closed=candle[4],
                  balance=state["balance"])
    state["trades"].append(closed)
    state["position"] = None
    return closed


def report(state, skipped, title):
    """Text summary of a simulated period."""
    trades = state["trades"]
    wins = sum(t["pnl"] > 0 for t in trades)
    lines = [f"📊 {title}", f"الصفقات المغلقة: {len(trades)} | رابحة: {wins} | خاسرة: {len(trades) - wins}"]
    if trades:
        peak = balance = state["start"]
        drop = 0.0
        for t in trades:
            balance = t["balance"]
            peak = max(peak, balance)
            drop = max(drop, (peak - balance) / peak * 100)
        ratio = sum(abs(t["target"] - t["entry"]) / abs(t["entry"] - t["stop"]) for t in trades) / len(trades)
        lines += [f"نسبة الربح: {wins / len(trades) * 100:.0f}%",
                  f"متوسط العائد/المخاطرة المخطط: {ratio:.2f}",
                  f"أكبر تراجع: {drop:.1f}% | الرسوم: {sum(t['fees'] for t in trades):.2f}$"]
    change = (state["balance"] / state["start"] - 1) * 100
    lines.append(f"الرصيد: {state['start']:.0f}$ ← {state['balance']:.2f}$ ({change:+.2f}%)")
    if state["position"]:
        lines.append("صفقة ما زالت مفتوحة (غير محسوبة).")
    lines.append(f"إشارات دخول لم تُنفّذ: {skipped}")
    return "\n".join(lines)


def summary(state):
    trades = state["trades"]
    wins = [t for t in trades if t["pnl"] > 0]
    change = (state["balance"] / state["start"] - 1) * 100
    lines = [f"💰 الرصيد الافتراضي: {state['balance']:.2f}$ (البداية {state['start']:.0f}$، {change:+.2f}%)",
             f"الصفقات المغلقة: {len(trades)} | رابحة: {len(wins)} | خاسرة: {len(trades) - len(wins)}"]
    if trades:
        lines.append(f"نسبة الربح: {len(wins) / len(trades) * 100:.0f}% | الرسوم: {sum(t['fees'] for t in trades):.2f}$")
    position = state["position"]
    if position:
        lines.append(f"صفقة مفتوحة: {'شراء' if position['side'] == 1 else 'بيع'} {position['pattern']} "
                     f"من {position['entry']:.1f} | وقف {position['stop']:.1f} | هدف {position['target']:.1f}")
    else:
        lines.append("لا توجد صفقة مفتوحة.")
    return "\n".join(lines)
