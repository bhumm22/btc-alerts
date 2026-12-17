"""BTC 15-minute alert check: runs once and exits (for GitHub Actions).

Secrets/settings come from environment variables:
  NTFY_TOPIC         required - your private ntfy topic
  ANTHROPIC_API_KEY  optional - enables AI explanations
  PRICE_LEVELS       optional - e.g. "100000,95000"
  MOVE_PCT           optional - default 1.0
  TEST               set to "1" to send a test ping with the current price
"""
import json
import os
import time
import urllib.request

PRODUCT = "BTC-USD"
GRANULARITY = 900  # 15 minutes
NTFY_TOPIC = os.environ["NTFY_TOPIC"]
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = "claude-sonnet-5-5"
LEVELS = [float(x) for x in os.environ.get("PRICE_LEVELS", "").split(",") if x.strip()]
MOVE_PCT = float(os.environ.get("MOVE_PCT", "1.0"))
RSI_LOW, RSI_HIGH = 30, 70
EMA_FAST, EMA_SLOW = 9, 21
TEST = os.environ.get("TEST") == "1"


def get_closed_candles():
    url = (f"https://api.exchange.coinbase.com/products/{PRODUCT}"
           f"/candles?granularity={GRANULARITY}")
    req = urllib.request.Request(url, headers={"User-Agent": "btc-alerts"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.load(r)
    data.sort(key=lambda c: c[0])  # [time, low, high, open, close, volume]
    now = time.time()
    return [c for c in data if c[0] + GRANULARITY <= now]


def ema(values, period):
    k = 2 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def rsi(closes, period=14):
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period
    out = [None] * period
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        rs = avg_g / avg_l if avg_l else float("inf")
        out.append(100 - 100 / (1 + rs))
    return [None] + out


def notify(title, msg):
    print(f"[ALERT] {title}: {msg}")
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=msg.encode("utf-8"),
        headers={"Title": title},
    )
    urllib.request.urlopen(req, timeout=15)


def explain(alert_title, alert_msg, candles):
    if not API_KEY:
        return ""
    closes = [c[4] for c in candles]
    r = rsi(closes)[-1]
    fast, slow = ema(closes, EMA_FAST)[-1], ema(closes, EMA_SLOW)[-1]
    context = (
        f"Alert: {alert_title} - {alert_msg}\n"
        f"Last 12 closes on the 15m chart: {[round(x) for x in closes[-12:]]}\n"
        f"RSI(14): {r:.1f} | EMA{EMA_FAST}: {fast:,.0f} | EMA{EMA_SLOW}: {slow:,.0f}\n"
        f"Last candle volume: {candles[-1][5]:.1f} BTC"
    )
    body = {
        "model": AI_MODEL,
        "max_tokens": 250,
        "system": (
            "You explain BTC 15-minute chart alerts to a trader in 2-3 short "
            "sentences: what happened, what the indicators say, and what to "
            "watch next. Be factual and neutral. Do not predict price or give "
            "financial advice."
        ),
        "messages": [{"role": "user", "content": context}],
    }
    try:
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "x-api-key": API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        return "".join(b.get("text", "") for b in data["content"]).strip()
    except Exception as e:
        print("AI explain failed:", e)
        return ""


def check(candles):
    closes = [c[4] for c in candles]
    price, prev = closes[-1], closes[-2]
    alerts = []

    for lvl in LEVELS:
        if (prev < lvl <= price) or (prev > lvl >= price):
            direction = "above" if price >= lvl else "below"
            alerts.append(("Level cross", f"BTC crossed {direction} {lvl:,.0f} (now {price:,.0f})"))

    move = (price - prev) / prev * 100
    if abs(move) >= MOVE_PCT:
        alerts.append(("Big move", f"BTC {move:+.2f}% in the last 15m candle (now {price:,.0f})"))

    r = rsi(closes)
    if r[-1] is not None and r[-2] is not None:
        if r[-2] < RSI_HIGH <= r[-1]:
            alerts.append(("RSI overbought", f"RSI {r[-1]:.1f} crossed above {RSI_HIGH} (price {price:,.0f})"))
        if r[-2] > RSI_LOW >= r[-1]:
            alerts.append(("RSI oversold", f"RSI {r[-1]:.1f} crossed below {RSI_LOW} (price {price:,.0f})"))

    fast, slow = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    if fast[-2] <= slow[-2] and fast[-1] > slow[-1]:
        alerts.append(("EMA bullish cross", f"EMA{EMA_FAST} crossed above EMA{EMA_SLOW} (price {price:,.0f})"))
    if fast[-2] >= slow[-2] and fast[-1] < slow[-1]:
        alerts.append(("EMA bearish cross", f"EMA{EMA_FAST} crossed below EMA{EMA_SLOW} (price {price:,.0f})"))

    return alerts


def main():
    candles = get_closed_candles()
    if len(candles) < 50:
        print("Not enough candles yet.")
        return

    price = candles[-1][4]
    if TEST:
        notify("BTC bot test", f"Setup works. BTC is {price:,.0f} right now.")
        return

    # Only act on a candle that closed within the last 15 minutes, so the same
    # candle isn't alerted twice by consecutive scheduled runs.
    age = time.time() - (candles[-1][0] + GRANULARITY)
    if age >= GRANULARITY:
        print(f"Latest closed candle is {age/60:.0f} min old; skipping.")
        return

    found = check(candles)
    if not found:
        print(f"No alerts. BTC {price:,.0f}")
    for title, msg in found:
        note = explain(title, msg, candles)
        notify(title, f"{msg}\n\n{note}" if note else msg)


if __name__ == "__main__":
    main()
