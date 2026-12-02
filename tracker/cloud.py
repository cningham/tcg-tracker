"""Cloud mode: run from GitHub Actions, no database, no web page.

The watchlist comes from watchlist.txt (or a WATCHLIST secret, which wins
if set and keeps the list private). One card per line:

    Charizard ex 199 | 50 | must: 199/165 | not: japanese, jumbo
    Pikachu 025 151  | 12.50
    Johnny Silverhand | 8 | bin-only

    search words | max £ incl. postage | options...

Options: "must: a, b" (title must contain all), "not: x, y" (title must not
contain any), "bin-only" (skip auctions). Lines starting with # are ignored.

Listings already alerted are remembered in seen.json, which the workflow keeps
in the Actions cache between runs.

Logs in a public repo are public, so this prints only counts, never card names,
prices or listing titles.
"""
import argparse
import json
import logging
import os
import time
from pathlib import Path

from . import bot as tgbot
from . import checker, config, notify
from .ebay import Ebay

log = logging.getLogger("tracker")


def parse_watchlist(text):
    cards, errors = [], []
    for n, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2:
            errors.append(f"line {n}: needs 'search words | max price'")
            continue
        try:
            max_price = float(parts[1].replace("£", "").replace(",", ""))
        except ValueError:
            errors.append(f"line {n}: max price isn't a number")
            continue
        card = {"name": parts[0], "query": parts[0], "max_price": max_price,
                "must_include": "", "exclude": "", "include_auctions": True}
        for opt in parts[2:]:
            key, _, val = opt.partition(":")
            key = key.strip().lower()
            if key in ("must", "must have"):
                card["must_include"] = val.strip()
            elif key in ("not", "exclude", "must not"):
                card["exclude"] = val.strip()
            elif key in ("min", "min condition", "condition"):
                from .condition import parse_level
                lvl = parse_level(val)
                if lvl is None:
                    errors.append(f"line {n}: unknown condition")
                else:
                    card["min_condition"] = lvl
            elif key == "collectr":
                card["collectr"] = val.strip()
            elif key in ("bin-only", "bin only", "no auctions"):
                card["include_auctions"] = False
            elif opt:
                errors.append(f"line {n}: unknown option")
        card["key"] = f"{card['query'].lower()}|{max_price:.2f}"
        cards.append(card)
    return cards, errors


def load_seen(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def save_seen(path, seen):
    # Keep it from growing forever: drop entries older than 30 days.
    cutoff = time.time() - 30 * 86400
    seen = {k: v for k, v in seen.items() if v >= cutoff}
    Path(path).write_text(json.dumps(seen))


BIN_LIMIT = 200


def check_all(ebay, cards, seen, conditions=None, sales=None, do_bin=True):
    """One pass over all cards. Returns (alerts sent, errors).
    Searches aren't capped at the max price, so the same results also feed
    the sold-price history; the price check happens below instead."""
    from .condition import ConditionChecker, label
    conditions = conditions or ConditionChecker(ebay)
    alerts = errors = 0
    for card in cards:
        kinds = [("FIXED_PRICE", None)] if do_bin else []
        # Auctions are always searched (even for Buy-It-Now-only cards) so
        # their final prices can be recorded; alerts still respect bin-only.
        kinds.append(("AUCTION", config.AUCTION_WINDOW_MINUTES))
        for kind, window in kinds:
            limit = BIN_LIMIT if kind == "FIXED_PRICE" else 50
            try:
                results = ebay.search(tgbot.search_words(card["query"]), None, kind=kind,
                                      ending_within_minutes=window, limit=limit)
            except Exception as e:
                errors += 1
                log.warning("search failed: %s", type(e).__name__)
                continue
            if sales is not None:
                relevant = [m for m in results
                            if checker.reject_reason(dict(card, max_price=10**6), m) is None]
                sales.observe(card, kind, relevant, complete=len(results) < limit)
            if kind == "AUCTION" and not card["include_auctions"]:
                continue
            for m in results:
                key = f"{card['key']}|{m['item_id']}"
                if key in seen or checker.reject_reason(card, m):
                    continue
                lvl, source = conditions.level(m)
                if card.get("min_condition") and lvl and lvl < card["min_condition"]:
                    continue  # worse than the card's minimum condition
                m["condition_label"] = label(lvl, source)
                subject, body = notify.format_alert(card, m)
                notify.send(subject, body)
                seen[key] = time.time()
                alerts += 1
    return alerts, errors


def load_watchlist_text(path="watchlist.txt"):
    """The WATCHLIST secret wins if set; otherwise watchlist.txt in the repo."""
    text = os.environ.get("WATCHLIST", "").strip()
    if text:
        return text
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def hello(cards, problems, quiet=False):
    """Confirm the setup works: test eBay, then send a Telegram/email summary."""
    lines = ["TCG Tracker check-in."]
    ok = True
    try:
        Ebay()._get_token()
        lines.append("eBay connection: OK")
    except Exception as e:
        ok = False
        err = str(e)
        if "invalid_client" in err:
            err = ("eBay rejected the keys. Check EBAY_CLIENT_ID is the App ID and "
                   "EBAY_CLIENT_SECRET is the Cert ID, both from the Production keyset "
                   "(not Sandbox), with no spaces.")
        log.info("eBay error: %s", err[:300])
        lines.append(f"eBay connection: FAILED. {err}"[:400])
    if cards:
        lines.append(f"Watching {len(cards)} card(s):")
        for c in cards:
            extra = "" if c["include_auctions"] else " (Buy It Now only)"
            lines.append(f"- {c['query']}: up to £{c['max_price']:.2f}{extra}")
    else:
        lines.append("No cards in the watchlist yet.")
    lines.append("To add a card, send me e.g.: /add Charizard ex 199/165 50\nSend /help for all commands.")
    for prob in problems:
        lines.append(f"Watchlist problem, {prob}")
    if quiet and ok and not problems:
        log.info("eBay connection: OK (no check-in message sent)")
        return
    # Check-ins arrive silently (no sound/buzz) unless something is wrong.
    res = notify.send("Tracker is set up", "\n".join(lines), silent=ok and not problems)
    for ch, err in res:
        log.info("%s: %s", ch, "sent" if err is None else f"FAILED: {err[:200]}")
    if not res:
        log.error("No alert channel: add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID secrets.")
    log.info("eBay connection: %s", "OK" if ok else "FAILED (check EBAY_CLIENT_ID / EBAY_CLIENT_SECRET)")
    if not ok or not res or any(err for _, err in res):
        raise SystemExit(1)


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--minutes", type=float, default=0,
                   help="keep checking for this many minutes (0 = check once)")
    p.add_argument("--every", type=float, default=config.CHECK_EVERY_MINUTES,
                   help="minutes between checks")
    p.add_argument("--seen", default="state/seen.json")
    p.add_argument("--watchlist", default="watchlist.txt")
    p.add_argument("--sales", default="data/sales.csv")
    p.add_argument("--quiet", action="store_true",
                   help="with --hello: only message if something is wrong")
    p.add_argument("--hello", action="store_true",
                   help="send a setup confirmation, then check once")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    # Keep third-party libraries from logging URLs (which can contain tokens).
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    ebay = Ebay()
    bot = tgbot.Bot(args.watchlist, ebay=ebay)
    if not args.hello:
        bot.poll(0)  # apply any commands sent while no run was active

    cards, problems = parse_watchlist(load_watchlist_text(args.watchlist))
    for prob in problems:
        log.warning("watchlist %s", prob)
    if args.hello:
        hello(cards, problems, quiet=args.quiet)
        try:
            tgbot.register_commands()
        except Exception as e:
            log.warning("Couldn't set Telegram command menu: %s", type(e).__name__)
        bot.poll(0)
        cards, _ = parse_watchlist(load_watchlist_text(args.watchlist))
    if not notify.channels():
        log.warning("No alert channel configured (Telegram or email secrets).")

    Path(args.seen).parent.mkdir(parents=True, exist_ok=True)
    seen = load_seen(args.seen)
    from .condition import ConditionChecker
    conditions = ConditionChecker(ebay)
    from .sales import SalesTracker
    sales = SalesTracker(Path(args.seen).parent / "sales_state.json", args.sales)
    deadline = time.time() + args.minutes * 60
    passes = 0
    while True:
        started = time.time()
        if cards:
            # Buy It Now every other pass (10 min), auctions every pass (5 min),
            # to stay well inside eBay's 5,000 calls a day.
            alerts, errors = check_all(ebay, cards, seen, conditions, sales, do_bin=passes % 2 == 0)
            save_seen(args.seen, seen)
            sales.save_state()
            passes += 1
            log.info("pass %d: %d card(s), %d alert(s), %d error(s), conditions looked up: %s",
                     passes, len(cards), alerts, errors, conditions.stats or "none")
        else:
            log.info("Watchlist is empty, nothing to check.")
        next_at = started + args.every * 60
        if next_at >= deadline:
            break
        if sales.new_sales >= 1 and passes % 6 == 0:
            tgbot.commit([args.sales], "Sales history update")
        # Between eBay checks, listen for Telegram commands.
        while time.time() < next_at:
            if bot.poll(next_at - time.time()):
                old_keys = {c["key"] for c in cards}
                cards, _ = parse_watchlist(load_watchlist_text(args.watchlist))
                fresh = [c for c in cards if c["key"] not in old_keys]
                if fresh:  # check newly added cards straight away
                    check_all(ebay, fresh, seen, conditions, sales)
                    save_seen(args.seen, seen)
            elif not tgbot.enabled():
                time.sleep(max(0, next_at - time.time()))
    if sales.new_sales:
        tgbot.commit([args.sales], "Sales history update")
        log.info("recorded %d sale(s) this run", sales.new_sales)


if __name__ == "__main__":
    main()
