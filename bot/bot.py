"""Bitcoin alert bot. Standard library only.

Modes (first argument):
  price  check BTC price moves and push an alert on a spike or crash
  news   ask Claude (with web search) if a market moving event just happened
  brief  daily summary of upcoming global events that can affect Bitcoin

Environment:
  NTFY_TOPIC         your private ntfy topic name (required)
  ANTHROPIC_API_KEY  needed for news and brief modes
  HOUR_MOVE_PCT      alert if BTC moves this much in 1 hour (default 3)
  DAY_MOVE_PCT       alert if BTC moves this much in 24 hours (default 5)
  COOLDOWN_HOURS     minimum hours between price alerts (default 2)
  CLAUDE_MODEL       model for news and brief (default claude-sonnet-5-6)
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

STATE_FILE = "state.json"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-6")
HOUR_MOVE = float(os.environ.get("HOUR_MOVE_PCT", "3"))
DAY_MOVE = float(os.environ.get("DAY_MOVE_PCT", "5"))
COOLDOWN = float(os.environ.get("COOLDOWN_HOURS", "2")) * 3600


def http_json(url, data=None, headers=None, timeout=60):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def notify(title, message, priority="default", tags=""):
    if not NTFY_TOPIC:
        print("NTFY_TOPIC not set, would send:", title, message)
        return
    req = urllib.request.Request(
        "https://ntfy.sh/" + NTFY_TOPIC,
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": priority, "Tags": tags},
    )
    urllib.request.urlopen(req, timeout=30).read()
    print("sent:", title)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def get_market():
    url = (
        "https://api.coingecko.com/api/v3/coins/markets?vs_currency=usd"
        "&ids=bitcoin&price_change_percentage=1h,24h,7d"
    )
    d = http_json(url, headers={"User-Agent": "btc-alert-bot"})[0]
    return {
        "price": d["current_price"],
        "h1": d.get("price_change_percentage_1h_in_currency") or 0.0,
        "d1": d.get("price_change_percentage_24h_in_currency") or 0.0,
        "d7": d.get("price_change_percentage_7d_in_currency") or 0.0,
    }


def price_check(state):
    m = get_market()
    print("BTC", m)
    hit = abs(m["h1"]) >= HOUR_MOVE or abs(m["d1"]) >= DAY_MOVE
    if not hit:
        return
    now = time.time()
    if now - state.get("last_price_alert", 0) < COOLDOWN:
        print("inside cooldown, skipping")
        return
    up = (m["h1"] if abs(m["h1"]) >= HOUR_MOVE else m["d1"]) > 0
    word = "SPIKE" if up else "CRASH"
    msg = "BTC ${:,.0f}\n1h {:+.1f}%  24h {:+.1f}%  7d {:+.1f}%".format(
        m["price"], m["h1"], m["d1"], m["d7"]
    )
    big = abs(m["h1"]) >= 2 * HOUR_MOVE
    notify(
        "Bitcoin " + word,
        msg,
        priority="urgent" if big else "high",
        tags="chart_with_upwards_trend" if up else "chart_with_downwards_trend",
    )
    state["last_price_alert"] = now


def ask_claude(prompt):
    data = {
        "model": MODEL,
        "max_tokens": 1500,
        "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 6}],
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {
        "x-api-key": API_KEY,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    resp = http_json("https://api.anthropic.com/v1/messages", data, headers, timeout=180)
    text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("no JSON in reply: " + text[:200])
    return json.loads(text[start : end + 1])


RULES = (
    "Report facts only, give no investment advice, verify every figure with web search, "
    "never invent events or causes, never use em dashes. "
)


def news_check(state):
    if not API_KEY:
        print("no ANTHROPIC_API_KEY, skipping news")
        return
    seen = state.setdefault("seen_events", [])
    prompt = (
        "You are a Bitcoin market watcher. " + RULES +
        "Search the web for breaking news from the last 2 hours that is likely to move the "
        "Bitcoin price: Fed or rate news, CPI or jobs data, SEC or government crypto rules, "
        "ETF decisions or big flows, exchange hacks, large whale or government wallet moves, "
        "corporate treasury buys or sales, wars, sanctions, tariffs, major stock or dollar moves. "
        "Also flag a major scheduled event (FOMC, CPI, jobs report, ETF decision) due within 3 hours. "
        "Already reported, do not repeat: " + json.dumps(seen[-20:]) + ". "
        'Reply with ONLY JSON: {"alert": true or false, "event_key": "short unique id", '
        '"headline": "max 80 chars", "summary": "max 3 short lines with source names", '
        '"confidence": "confirmed or likely or unclear"}. Set alert false if nothing notable.'
    )
    r = ask_claude(prompt)
    print("news result:", r)
    if not r.get("alert"):
        return
    key = r.get("event_key", r.get("headline", ""))
    if key in seen:
        return
    notify(
        r.get("headline", "Bitcoin news"),
        "{}\nConfidence: {}".format(r.get("summary", ""), r.get("confidence", "unclear")),
        priority="high",
        tags="newspaper",
    )
    seen.append(key)
    state["seen_events"] = seen[-50:]


def brief(state):
    if not API_KEY:
        print("no ANTHROPIC_API_KEY, skipping brief")
        return
    prompt = (
        "You are a Bitcoin research bot for a user in Germany (Europe/Berlin time). " + RULES +
        "Search the web and write a morning brief with: current BTC/USD price and 24h change; "
        "the next 14 days of events that can affect Bitcoin (FOMC and Fed speakers, CPI, jobs, "
        "ECB and BoJ decisions, SEC or ETF deadlines, crypto legislation, options and futures "
        "expiries, large coin distributions, geopolitical dates) sorted by date in Berlin time "
        "with impact high, medium or low; and 3 bullets on what moved the market in the last 24 hours. "
        "Under 200 words. If a date is unconfirmed say so. "
        'Reply with ONLY JSON: {"headline": "one line with the price", "brief": "the text"}.'
    )
    r = ask_claude(prompt)
    notify(r.get("headline", "Bitcoin morning brief"), r.get("brief", ""), tags="calendar")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "price"
    state = load_state()
    try:
        {"price": price_check, "news": news_check, "brief": brief}[mode](state)
    except (urllib.error.URLError, ValueError, KeyError, IndexError) as e:
        print("error in", mode, ":", repr(e))
        sys.exit(1)
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
