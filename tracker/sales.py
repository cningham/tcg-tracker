"""UK sold-price history, recorded by the tracker itself.

eBay's sold-items API (Marketplace Insights) is limited to approved
businesses, so instead we watch the listings the tracker already fetches:

- Auction: seen with bids, then its end time passes -> sold at the last bid
  we saw (checked every few minutes, so late snipes can push the real price
  a little higher).
- Buy It Now: disappears from the search twice in a row, well before its
  end date -> counted as sold. A seller ending the listing early looks the
  same, so these are "likely sold".

Only listings located in the UK are counted. History lives in
data/sales.csv (committed to the repo); what's currently listed lives in
state/sales_state.json (kept in the Actions cache).
"""
import csv
import json
import statistics
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

FIELDS = ["sold_at", "card", "kind", "price", "postage", "total", "title", "item_id", "url"]


def card_key(card):
    return " ".join(card["query"].lower().split())


def _ts(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


class SalesTracker:
    def __init__(self, state_path="state/sales_state.json", sales_path="data/sales.csv"):
        self.state_path = Path(state_path)
        self.sales_path = Path(sales_path)
        try:
            self.state = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            self.state = {}
        self.new_sales = 0

    # -- recording ----------------------------------------------------------
    def observe(self, card, kind, results, complete=True, now=None):
        """Feed one search result. `complete` is False when the search hit its
        limit, so listings missing from it may just be further down."""
        now = now or time.time()
        key = card_key(card)
        seen = self.state.setdefault(key, {})
        current = {m["item_id"]: m for m in results if m.get("country") == "GB"}
        top_price = max((m["price"] for m in results), default=0)

        for item_id, m in current.items():
            seen[item_id] = {
                "kind": kind, "price": m["price"], "postage": m["postage"], "total": m["total"],
                "title": m["title"][:120], "url": m["url"], "ends_at": m.get("ends_at"),
                "bids": m.get("bids") or 0, "last_seen": now, "missing": 0,
            }

        for item_id in list(seen):
            s = seen[item_id]
            if s["kind"] != kind or item_id in current:
                continue
            end = _ts(s.get("ends_at"))
            if kind == "AUCTION":
                # Auction searches only cover ones ending soon; wait for the end.
                if end and end <= now:
                    if s["bids"] > 0:
                        self._record(key, s, item_id, end)
                    del seen[item_id]
                elif now - s["last_seen"] > 2 * 86400:
                    del seen[item_id]
                continue
            # Buy It Now
            if not complete and s["price"] > top_price:
                continue  # probably just beyond the results we fetched
            if end and end <= now + 3600:
                del seen[item_id]  # listing simply ran out
                continue
            s["missing"] += 1
            if s["missing"] >= 2:
                self._record(key, s, item_id, s["last_seen"])
                del seen[item_id]

    def _record(self, key, s, item_id, when):
        new_file = not self.sales_path.exists()
        self.sales_path.parent.mkdir(parents=True, exist_ok=True)
        with self.sales_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            if new_file:
                w.writeheader()
            w.writerow({
                "sold_at": datetime.fromtimestamp(when, timezone.utc).isoformat(timespec="minutes"),
                "card": key, "kind": "auction" if s["kind"] == "AUCTION" else "buy it now",
                "price": f"{s['price']:.2f}",
                "postage": "" if s["postage"] is None else f"{s['postage']:.2f}",
                "total": f"{s['total']:.2f}", "title": s["title"], "item_id": item_id, "url": s["url"],
            })
        self.new_sales += 1

    def save_state(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(self.state))


# -- reporting --------------------------------------------------------------

def load_sales(path="data/sales.csv"):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def _median(xs):
    return statistics.median(xs) if xs else None


def report(card, days=30, path="data/sales.csv", now=None):
    """Plain-text summary of UK sales for a card over the last `days`."""
    now = now or datetime.now(timezone.utc)
    key = card_key(card)
    rows = [r for r in load_sales(path) if r["card"] == key]
    started = min((r["sold_at"] for r in load_sales(path)), default=None)
    since = now - timedelta(days=days)
    recent = sorted((r for r in rows if datetime.fromisoformat(r["sold_at"]) >= since),
                    key=lambda r: r["sold_at"])
    title = f"UK sales for \"{card['query']}\", last {days} days"
    if not recent:
        note = (f"\nI've been recording sales since {started[:10]}." if started
                else "\nI've only just started recording sales, so check back in a few days.")
        return f"{title}: none recorded yet.{note}"

    totals = [float(r["total"]) for r in recent]
    lines = [f"{title}: {len(recent)} sold",
             f"Median £{_median(totals):.2f} · lowest £{min(totals):.2f} · highest £{max(totals):.2f} (incl. postage)"]

    # Trend: second half of the period vs first half.
    mid = now - timedelta(days=days / 2)
    first = [float(r["total"]) for r in recent if datetime.fromisoformat(r["sold_at"]) < mid]
    second = [float(r["total"]) for r in recent if datetime.fromisoformat(r["sold_at"]) >= mid]
    half = f"{days / 2:g}"
    if first and second:
        a, b = _median(first), _median(second)
        change = (b - a) / a * 100 if a else 0
        arrow = "up" if change > 5 else "down" if change < -5 else "flat"
        lines.append(f"Trend: {arrow} {change:+.0f}% (median £{b:.2f} in the last {half} days "
                     f"vs £{a:.2f} in the {half} before, {len(second)} vs {len(first)} sales)")
    else:
        lines.append("Trend: not enough sales in both halves of the period yet.")

    lines.append("\nLatest:")
    for r in recent[-8:][::-1]:
        tag = "auction" if r["kind"] == "auction" else "BIN, likely sold"
        lines.append(f"{r['sold_at'][8:10]}/{r['sold_at'][5:7]}  £{float(r['total']):.2f}  {tag}")
    if started and datetime.fromisoformat(started) > since:
        lines.append(f"\n(Recording started {started[:10]}, so this covers less than {days} days.)")
    return "\n".join(lines)


def parse_days(text, default=30):
    """'14', '14d', '2w', '2 weeks', '1m' -> days."""
    import re
    m = re.fullmatch(r"\s*(\d+)\s*(d|day|days|w|wk|week|weeks|m|month|months)?\s*", text or "", re.I)
    if not m:
        return default if not (text or "").strip() else None
    n, unit = int(m.group(1)), (m.group(2) or "d").lower()
    return n * (7 if unit.startswith("w") else 30 if unit.startswith("m") else 1)


def one_line(card, days=30, path="data/sales.csv", now=None):
    now = now or datetime.now(timezone.utc)
    key = card_key(card)
    since = now - timedelta(days=days)
    rows = [r for r in load_sales(path)
            if r["card"] == key and datetime.fromisoformat(r["sold_at"]) >= since]
    if not rows:
        return f"{card['query']}: no sales recorded"
    totals = [float(r["total"]) for r in rows]
    return f"{card['query']}: {len(rows)} sold, median £{_median(totals):.2f}"
