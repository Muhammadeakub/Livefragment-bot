import asyncio
import json
import os
import random
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from telethon import TelegramClient
from telethon.sessions import StringSession

# ================= CONFIG =================
# All values come from environment variables. In GitHub Actions these are
# injected from repository Secrets (see the workflow file). For local testing
# you can `export` them yourself before running the script.

_required = ("API_ID", "API_HASH", "BOT_TOKEN", "SESSION_STRING")
_missing = [k for k in _required if not os.environ.get(k)]
if _missing:
    raise SystemExit(
        f"❌ Ei environment variable(gula) paoa jayni: {', '.join(_missing)}\n"
        f"   GitHub repo Settings > Secrets and variables > Actions e eigula set koro."
    )

API_ID         = int(os.environ["API_ID"])
API_HASH       = os.environ["API_HASH"]
BOT_TOKEN      = os.environ["BOT_TOKEN"]
SESSION_STRING = os.environ["SESSION_STRING"]
_target_raw = os.environ.get("TARGET", "@muhammadeakub").strip()
if _target_raw.lstrip("-").isdigit():
    TARGET = int(_target_raw)   # numeric chat/user ID must be passed as int, not string
else:
    TARGET = _target_raw        # @username stays as-is

BATCH_SIZE       = 5
BATCH_DELAY_MIN  = 2.0   # seconds
BATCH_DELAY_MAX  = 4.0   # seconds
MAX_RETRY        = 2

BASE_DIR       = Path(__file__).resolve().parent
USERNAMES_FILE = BASE_DIR / "usernames.txt"
HISTORY_FILE   = BASE_DIR / "history.json"
# ===========================================

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/126.0.0.0 Mobile Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

executor = ThreadPoolExecutor(max_workers=BATCH_SIZE)


def load_usernames() -> list:
    """Reads usernames.txt (one per line, '#' comments allowed, leading '@' stripped)."""
    if not USERNAMES_FILE.exists():
        raise SystemExit(f"❌ usernames.txt paoa jayni ekhane: {USERNAMES_FILE}")

    lines = USERNAMES_FILE.read_text(encoding="utf-8").splitlines()
    result = []
    for ln in lines:
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        result.append(ln.lstrip("@"))
    return result


def load_history() -> dict:
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def save_history(history: dict):
    HISTORY_FILE.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")


def fetch_sync(username: str) -> dict:
    res = {
        "username": username,
        "status": "—",
        "min_bid_ton": "—",
        "min_bid_usd": "—",
        "highest_bid_ton": None,
        "highest_bid_usd": None,
        "_debug": ""
    }
    url = f"https://fragment.com/username/{username}"
    last_err = ""
    for attempt in range(MAX_RETRY + 1):
        try:
            with requests.Session() as s:
                s.headers.update(HEADERS)
                r = s.get(url, timeout=20, allow_redirects=True)
                html = r.text

                if r.status_code >= 500 or r.status_code == 403 or "Just a moment" in html or "Checking your browser" in html:
                    last_err = f"HTTP {r.status_code}"
                    import time
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if r.status_code == 404:
                    res["status"] = "Not on Fragment"
                    return res

                return parse_fragment(username, html, r.status_code)
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)[:40]}"
            import time
            time.sleep(1.5 * (attempt + 1))

    res["status"] = "Unknown"
    return res


def parse_fragment(username: str, html: str, code: int) -> dict:
    res = {
        "username": username,
        "status": "—",
        "min_bid_ton": "—",
        "min_bid_usd": "—",
        "highest_bid_ton": None,
        "highest_bid_usd": None,
        "_debug": ""
    }
    if code == 404:
        res["status"] = "Not on Fragment"
        return res

    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    text = soup.get_text(" ", strip=True)
    clean = re.sub(re.escape(username), " ", text, flags=re.IGNORECASE)

    # The real status badge sits right after "<username>.t.me" on the page, e.g.
    # "addicting.t.me On auction". Matching it there avoids false hits from boilerplate
    # text elsewhere on the page that happens to contain words like "available".
    badge_match = re.search(r'\.t\.me\s*(On\s*auction|Sold|Available|Taken|Unavailable)', clean, re.IGNORECASE)
    if badge_match:
        badge = badge_match.group(1).lower().replace(" ", "")
        if badge == "onauction":
            res["status"] = "On Auction"
        elif badge == "sold":
            res["status"] = "Sold"
        elif badge == "available":
            res["status"] = "Available"
        else:
            res["status"] = "Taken"
    elif re.search(r'\bsold\b', clean, re.IGNORECASE):
        res["status"] = "Sold"
    elif re.search(r'\btaken\b|\bunavailable\b', clean, re.IGNORECASE):
        res["status"] = "Taken"
    elif re.search(r'\bavailable\b', clean, re.IGNORECASE):
        res["status"] = "Available"
    else:
        res["status"] = "Unknown"

    # ─── Auction table: "Highest Bid | Bid Step | Minimum Bid" (in that column order) ───
    # Fragment shows these as numbers in a row once at least one bid has been placed:
    #   <highest> ~$<usd>   <step> [<pct>%]   <minimum> ~$<usd>
    # The "%" after bid step isn't always shown, so it's optional here.
    auction_table = re.search(
        r'Highest\s*Bid\s*Bid\s*Step\s*Minimum\s*Bid\s*'
        r'(\d[\d,]*(?:\.\d+)?)\s*(?:~\s*\$\s*(\d[\d,]*(?:\.\d+)?))?\s*'   # highest bid + usd
        r'(\d[\d,]*(?:\.\d+)?)\s*(?:\d+\s*%\s*)?\s*'                     # bid step amount + optional pct (ignored)
        r'(\d[\d,]*(?:\.\d+)?)\s*(?:~\s*\$\s*(\d[\d,]*(?:\.\d+)?))?',    # minimum bid + usd
        clean, re.IGNORECASE
    )

    if auction_table:
        res["highest_bid_ton"] = auction_table.group(1).replace(",", "")
        if auction_table.group(2):
            res["highest_bid_usd"] = auction_table.group(2).replace(",", "")
        res["min_bid_ton"] = auction_table.group(4).replace(",", "")
        if auction_table.group(5):
            res["min_bid_usd"] = auction_table.group(5).replace(",", "")
    else:
        # No bids placed yet (or a different layout) — fall back to a plain "Minimum Bid: X" read
        min_bid_pattern = re.search(
            r'minimum\s+bid\s*:?\s*([\d][\d,]*(?:\.\d+)?)\s*(?:~\s*\$\s*([\d][\d,]*(?:\.\d+)?))?',
            clean, re.IGNORECASE
        )
        if min_bid_pattern:
            res["min_bid_ton"] = min_bid_pattern.group(1).replace(",", "")
            if min_bid_pattern.group(2):
                res["min_bid_usd"] = min_bid_pattern.group(2).replace(",", "")
        else:
            fallback = re.search(r'(?:minimum|bid)\s*:?\s*([\d][\d,]*(?:\.\d+)?)', clean, re.IGNORECASE)
            if fallback:
                res["min_bid_ton"] = fallback.group(1).replace(",", "")

        has_bid_activity = bool(re.search(r'(\d[\d,]*(?:\.\d+)?)\s+bids?\b', clean, re.IGNORECASE))
        if has_bid_activity:
            res["highest_bid_ton"] = "?"  # bids exist but we couldn't parse the table

    if res["min_bid_ton"] == "—" and not res["highest_bid_ton"]:
        res["_debug"] = html[:600]

    return res


async def check_one(username: str) -> dict:
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(executor, fetch_sync, username)


# ================= 12-HOURLY NOTIFICATION =================
# User format (2026-12-16):
#   🔔 notify
#   @ai390 → Available
#   Bid: 10 GRAM
#
#   Count: Available 667 · OnAction 1 · Taken 884 · Sold 2 · Unknown 24
# Workflow runs every 12 hours (08:00/20:00 Bangladesh = 02:00/14:00 UTC)
# and EVERY run sends a
# message: the FULL Available/OnAction/Taken/Sold/Unknown list first, then a
# No change/Changed footer, with the Count line last; 3900-char chunks.
# Notify header: <tg-emoji emoji-id="4915820259044230152">🔔</tg-emoji> notify (parse_mode="html").

def normalize_status(status: str) -> str:
    """Map raw checker status to the user's 5 notify statuses."""
    s = (status or "").strip()
    if s == "Available":
        return "Available"
    if s == "On Auction":
        return "OnAction"
    if s == "Sold":
        return "Sold"
    if s == "Taken":
        return "Taken"
    # Unknown / Not on Fragment / CF challenge / 403 / errors -> Unknown
    return "Unknown"


def fmt_num(n) -> str:
    try:
        f = float(n)
        if f.is_integer():
            return f"{int(f):,}"
        return f"{f:,.2f}"
    except (TypeError, ValueError):
        return str(n)


def bid_value(r):
    """Numeric min bid, or None when there is no bid."""
    try:
        return float(r.get("min_bid_ton"))
    except (TypeError, ValueError):
        return None


def is_changed(r: dict, prev) -> bool:
    """True only when a previously-seen name changed status or bid.
    First-seen names (no prev) seed silently -> False."""
    if not prev:
        return False
    cur = normalize_status(r.get("status"))
    old = normalize_status(prev.get("status"))
    if cur == "Unknown" or old == "Unknown":
        return False
    if cur != old:
        return True
    return bid_value(r) != bid_value(prev)


def effective_results(results: list, history: dict) -> list:
    """Unknown results keep previously known values so they neither notify nor overwrite history."""
    effective = []
    for r in results:
        prev = history.get(r["username"])
        if prev and normalize_status(r.get("status")) == "Unknown" and normalize_status(prev.get("status")) != "Unknown":
            kept = dict(r)
            for field in ("status", "min_bid_ton", "min_bid_usd", "highest_bid_ton", "highest_bid_usd"):
                kept[field] = prev.get(field, kept.get(field))
            kept["_debug"] = ""
            effective.append(kept)
        else:
            effective.append(r)
    return effective


def notify_block(r: dict) -> str:
    status = normalize_status(r.get("status"))
    lines = [f"@{r['username']} → {status}"]
    bid = bid_value(r)
    if status in ("Available", "OnAction") and bid is not None:
        lines.append(f"Bid: {fmt_num(bid)} GRAM")
    return "\n".join(lines)


def count_line(results: list) -> str:
    counts = {"Available": 0, "OnAction": 0, "Taken": 0, "Sold": 0, "Unknown": 0}
    for r in results:
        counts[normalize_status(r.get("status"))] += 1
    return (
        f"Count: Available {counts['Available']} · OnAction {counts['OnAction']} · "
        f"Taken {counts['Taken']} · Sold {counts['Sold']} · Unknown {counts['Unknown']} · Total {len(results)}"
    )


def make_notify_message(results: list, history: dict) -> str:
    """Full list first, then No change/Changed footer, Count as the last line."""
    lines = ['<tg-emoji emoji-id="4915820259044230152">🔔</tg-emoji> notify']
    for status in ("Available", "OnAction", "Taken", "Sold", "Unknown"):
        group = [r for r in results if normalize_status(r.get("status")) == status]
        lines.append("")
        lines.append(f"{status} ({len(group)}):")
        if group:
            lines.extend(notify_block(r) for r in group)
        else:
            lines.append("(none)")
    changed = [r for r in results if is_changed(r, history.get(r["username"]))]
    lines.append("")
    if changed:
        lines.append(f"Changed ({len(changed)}):")
        lines.extend(notify_block(r) for r in changed)
    else:
        lines.append("No change")
    lines.append("")
    lines.append(count_line(results))
        return "\n".join(lines)


async def main():
    usernames = load_usernames()
    history = load_history()

    print(f"🧪 Fragment Checker | {len(usernames)} usernames")

    results = []
    for i in range(0, len(usernames), BATCH_SIZE):
        batch = usernames[i:i + BATCH_SIZE]
        tasks = [check_one(u) for u in batch]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        for username, r in zip(batch, batch_results):
            if isinstance(r, Exception):
                results.append({
                    "username": username, "status": f"❌ {str(r)[:30]}",
                    "min_bid_ton": "—", "min_bid_usd": "—",
                    "highest_bid_ton": None, "highest_bid_usd": None, "_debug": ""
                })
            else:
                results.append(r)

        print(f"✅ [{min(i+BATCH_SIZE, len(usernames))}/{len(usernames)}]")
        await asyncio.sleep(random.uniform(BATCH_DELAY_MIN, BATCH_DELAY_MAX))

    # Unknown recheck: a name that would newly notify as Unknown gets one
    # extra check first, so a transient block/error does not false-alert.
    for idx, r in enumerate(results):
        prev = history.get(r["username"])
        if (prev and normalize_status(r["status"]) == "Unknown"
                and normalize_status(prev.get("status")) != "Unknown"):
            retry = await check_one(r["username"])
            if normalize_status(retry["status"]) != "Unknown":
                results[idx] = retry
            await asyncio.sleep(random.uniform(BATCH_DELAY_MIN, BATCH_DELAY_MAX))

    # Every run sends the full status list, change footer, Count last
    results = effective_results(results, history)
    message = make_notify_message(results, history)

    bot = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
    await bot.start(bot_token=BOT_TOKEN)
    print("✅ Bot connected")

    # split the full list into 3900-char chunks for Telegram's ~4096 char limit
    chunks = []
    current = ""
    for part in message.splitlines():
        candidate = (current + "\n" + part) if current else part
        if len(candidate) > 3900 and current:
            chunks.append(current)
            current = part
        else:
            current = candidate
    if current:
        chunks.append(current)

    for c in chunks:
        await bot.send_message(TARGET, c, parse_mode="html")
        await asyncio.sleep(1)
    await bot.disconnect()
    print(f"🔔 Notify sent ({len(chunks)} message(s))")

    # update history for next run's comparison (first-seen names seed here)
    new_history = {r["username"]: {k: v for k, v in r.items() if k != "_debug"} for r in results}
    save_history(new_history)

    print("🎉 Done!")


if __name__ == "__main__":
    asyncio.run(main())
