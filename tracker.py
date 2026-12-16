#!/usr/bin/env python3
"""Watch price tracker: checks Amazon.in / Flipkart prices and alerts on drops.

Standard library only. Configuration lives in products.json; state.json and
history.csv are written next to this file.

Alerts go to:
  * ntfy (Android push) if NTFY_TOPIC is set
  * email via Gmail if GMAIL_USER, GMAIL_APP_PASSWORD and ALERT_EMAIL are set

Usage:
  python3 tracker.py            # normal run (reads/writes state, sends alerts)
  python3 tracker.py --dry-run  # fetch and print only; no state, no alerts
  python3 tracker.py --test-alert  # send a test notification and exit
"""
from __future__ import annotations

import csv
import gzip
import html
import json
import os
import random
import re
import smtplib
import sys
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
PRODUCTS_FILE = HERE / "products.json"
STATE_FILE = HERE / "state.json"
HISTORY_FILE = HERE / "history.csv"

IST = timezone(timedelta(hours=5, minutes=30))
FAILS_BEFORE_ALERT = 3

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
]


class FetchError(Exception):
    """The page could not be read (network error, block page, layout change)."""


# --------------------------------------------------------------------------- fetching

def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-IN,en-GB;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            enc = resp.headers.get("Content-Encoding", "")
    except urllib.error.HTTPError as e:
        raise FetchError(f"HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FetchError(f"network error: {e}") from None
    if enc == "gzip":
        body = gzip.decompress(body)
    elif enc == "deflate":
        body = zlib.decompress(body)
    return body.decode("utf-8", errors="ignore")


def to_int(s: str) -> int:
    return int(float(s.replace(",", "").strip()))


def text_of(fragment: str) -> str:
    fragment = re.sub(r"<style.*?</style>|<script.*?</script>", " ", fragment, flags=re.S)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_amazon(page: str) -> tuple[Optional[int], bool]:
    if "validateCaptcha" in page or "Type the characters you see in this image" in page:
        raise FetchError("Amazon showed a captcha (IP is being blocked)")
    if 'id="productTitle"' not in page:
        raise FetchError("Amazon returned a page without a product (likely a block page)")

    avail = re.search(r'<div id="availability".{0,1500}', page, re.S)
    avail_text = text_of(avail.group(0)) if avail else ""
    if "Currently unavailable" in avail_text or "out of stock" in avail_text.lower():
        return None, False

    for block_id in ("corePriceDisplay_desktop_feature_div", "corePrice_feature_div",
                     "apex_desktop", "corePrice_desktop"):
        m = re.search(rf'id="{block_id}".{{0,4000}}?a-price-whole">([\d,]+)', page, re.S)
        if m:
            return to_int(m.group(1)), True
    if 'id="add-to-cart-button"' not in page:
        return None, False
    raise FetchError("Amazon page loaded but no price was found (layout may have changed)")


def parse_flipkart(page: str) -> tuple[Optional[int], bool]:
    if re.search(r"<title>[^<]*(Are you a human|Access Denied|Site Maintenance)", page, re.I):
        raise FetchError("Flipkart showed a block page (IP is being blocked)")

    status = re.search(r'"availabilityStatus"\s*:\s*"([A-Z_]+)"', page)
    if status and status.group(1) != "IN_STOCK":
        return None, False
    if "schema.org/OutOfStock" in page and "schema.org/InStock" not in page:
        return None, False

    m = re.search(r'"finalPrice"\s*:\s*(\d+)', page)
    if not m:
        m = re.search(r'"@type"\s*:\s*"Offer".{0,300}?"price"\s*:\s*"?([\d.]+)', page, re.S)
    if not m:
        m = re.search(r'"price"\s*:\s*"?([\d.]+)', page)
    if m:
        return to_int(m.group(1)), True
    raise FetchError("Flipkart page loaded but no price was found (layout may have changed or blocked)")


PARSERS = {"amazon": parse_amazon, "flipkart": parse_flipkart}


def check(product: dict) -> tuple[Optional[int], bool]:
    """Returns (price, in_stock). Retries once on failure."""
    parser = PARSERS[product["store"]]
    last_err: Optional[FetchError] = None
    for attempt in range(2):
        try:
            return parser(fetch(product["url"]))
        except FetchError as e:
            last_err = e
            if attempt == 0:
                time.sleep(random.uniform(4, 8))
    assert last_err is not None
    raise last_err


# --------------------------------------------------------------------------- alerts

def rupees(n: int) -> str:
    s = str(n)
    if len(s) > 3:  # Indian grouping: 1,23,456
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        s = f"{head},{tail}"
    return f"₹{s}"


def notify(title: str, message: str, click: Optional[str] = None, priority: int = 4,
           tags: str = "watch") -> None:
    print(f"\n>>> ALERT: {title}\n{message}\n")
    sent = False

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if topic:
        payload = {"topic": topic, "title": title, "message": message,
                   "priority": priority, "tags": tags.split(",")}
        if click:
            payload["click"] = click
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        req = urllib.request.Request(server, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=20).read()
            sent = True
        except Exception as e:  # don't let a notification failure kill the run
            print(f"ntfy failed: {e}", file=sys.stderr)

    user, pwd, to = (os.environ.get(k, "").strip()
                     for k in ("GMAIL_USER", "GMAIL_APP_PASSWORD", "ALERT_EMAIL"))
    if user and pwd and to:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = title, user, to
        msg.set_content(message + (f"\n\n{click}" if click else ""))
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
                s.login(user, pwd.replace(" ", ""))
                s.send_message(msg)
            sent = True
        except Exception as e:
            print(f"email failed: {e}", file=sys.stderr)

    if not sent:
        print("(no notification channel configured or all failed)", file=sys.stderr)


# --------------------------------------------------------------------------- state

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def append_history(now: str, product: dict, price: Optional[int], in_stock: bool) -> None:
    new = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time_ist", "id", "store", "in_stock", "price"])
        w.writerow([now, product["id"], product["store"], in_stock, price if price is not None else ""])


def run(dry_run: bool) -> int:
    cfg = load_json(PRODUCTS_FILE, None)
    if not cfg:
        print("products.json missing or invalid", file=sys.stderr)
        return 2
    default_drop = int(cfg.get("default_min_drop", 150))
    state = load_json(STATE_FILE, {"products": {}})
    pstate = state.setdefault("products", {})
    first_run = not pstate
    now = datetime.now(IST).strftime("%Y-%m-%d %H:%M")
    summary = []

    for i, p in enumerate(cfg["products"]):
        if i:
            time.sleep(random.uniform(2, 5))
        st = pstate.setdefault(p["id"], {})
        min_drop = int(p.get("min_drop", default_drop))
        label = f"{p['name']} ({p['store'].capitalize()})"
        try:
            price, in_stock = check(p)
        except FetchError as e:
            print(f"[FAIL] {label}: {e}")
            st["fail_count"] = st.get("fail_count", 0) + 1
            st["last_error"] = str(e)
            if st["fail_count"] == FAILS_BEFORE_ALERT and not dry_run:
                notify(f"Tracker can't read {p['store'].capitalize()}",
                       f"{label} failed {FAILS_BEFORE_ALERT} checks in a row.\nLast error: {e}",
                       click=p["url"], priority=3, tags="warning")
            summary.append(f"{label}: error")
            continue

        shown = rupees(price) if price is not None else "-"
        print(f"[OK]   {label}: {'in stock' if in_stock else 'OUT OF STOCK'} {shown}")
        summary.append(f"{label}: {shown if in_stock else 'out of stock'}")

        if st.get("fail_count", 0) >= FAILS_BEFORE_ALERT and not dry_run:
            notify(f"Tracker working again: {p['store'].capitalize()}",
                   f"{label} is readable again. Current: {shown}", click=p["url"],
                   priority=2, tags="white_check_mark")
        st["fail_count"] = 0
        st.pop("last_error", None)

        was_in_stock = st.get("in_stock")
        baseline = st.get("baseline")
        changed = (price != st.get("last_price")) or (in_stock != was_in_stock)

        if in_stock and price is not None:
            if baseline is None:
                st["baseline"] = price
            elif price <= baseline - min_drop:
                if not dry_run:
                    notify(f"Price drop {rupees(baseline - price)}: {p['name']}",
                           f"{label}\nNow {rupees(price)} (was {rupees(baseline)})\n"
                           f"Lowest seen: {rupees(min(price, st.get('lowest', price)))}",
                           click=p["url"], priority=5, tags="moneybag,chart_with_downwards_trend")
                st["baseline"] = price
            if was_in_stock is False and not dry_run:
                notify(f"Back in stock: {p['name']}", f"{label} is available at {shown}",
                       click=p["url"], priority=5, tags="tada")
            st["lowest"] = min(price, st.get("lowest", price))
        st["last_price"] = price
        st["in_stock"] = in_stock
        st["last_ok_date"] = now[:10]  # date only, so state.json changes at most daily
        st.pop("last_ok", None)
        if changed and not dry_run:
            append_history(now, p, price, in_stock)

    if first_run and not dry_run:
        notify("Watch price tracker is running",
               "Now tracking:\n" + "\n".join(summary), priority=3, tags="eyes")

    # Drop state for products removed from products.json.
    for pid in list(pstate):
        if pid not in {p["id"] for p in cfg["products"]}:
            del pstate[pid]

    # One write per day even with no price change keeps the repo "active",
    # so GitHub does not disable the schedule after 60 quiet days.
    state["last_run_date"] = now[:10]
    if not dry_run:
        STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    if "--test-alert" in sys.argv:
        notify("Test alert from watch tracker", "If you see this, notifications work.",
               priority=3, tags="bell")
        sys.exit(0)
    sys.exit(run(dry_run="--dry-run" in sys.argv))
