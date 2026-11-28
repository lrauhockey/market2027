"""Congress mirror: mirror one House member's disclosed stock trades (PLAN section 4).

`pick` (the first trading day of each month, 09:30 New York) imports new
disclosures and asks the `picker` slot to choose one of the 10 most active
members. `mirror` (every trading day 09:35) imports again and mirrors the
followed member's disclosures published since the last run: a purchase buys 6%
of starting cash, a sale closes the position. A mirror run in a month with no
pick yet picks first. `checks` (every 5 minutes in market hours) runs the
trailing stop's ladder (`rules.check`) with adds of 25% and 40% of the initial
buy, and sells disclosed sales left on the closing list. See docs/AI-DECISIONS.md.
"""
import re
from datetime import UTC, time, timedelta
from decimal import ROUND_DOWN, ROUND_FLOOR, Decimal
from pathlib import Path

from engine import decisions
from engine.schedule import market_days, market_interval, monthly
from engine.strategy import Order, Strategy
from llm.errors import InvalidReplyError, LLMError
from marketdata.calendar import NEW_YORK
from marketdata.congress.base import PAPER, PARSED
from marketdata.congress.house import HouseClerkSource
from marketdata.congress.importer import import_disclosures
from marketdata.congress.store import CongressStore
from strategies.prompt_text import CENT, fill, new_york_time, number, percent, usd
from strategies.trailing_stop import ladder_checks, reconcile, rules

HERE = Path(__file__).resolve().parent
ASSET_CLASS = "stock"
INITIAL = Decimal("0.06")  # of starting cash
ADD_15 = Decimal("0.25")  # of the initial buy
ADD_20 = Decimal("0.40")  # of the initial buy
MAX_POSITIONS = 10
CANDIDATES = 10
CANDIDATE_DAYS = 60  # filing dates counted for activity
ACT_DAYS = 45  # filing dates acted on
TRADES_SHOWN = 15  # newest mirrorable trades per candidate in the prompt
PICK_AT = time(9, 30)  # New York
MIRROR_AT = time(9, 35)  # New York
CHECK_MINUTES = 5
MIRRORABLE = ("ST", "EF")  # stock and exchange-traded fund asset codes
SIDES = {"purchase": "buy", "sale": "sell", "partial_sale": "sell"}
# A possible US stock symbol (BRK.B included). Alpaca fails the whole quote call on an invalid
# symbol (BRK-B, 9988), so a filed ticker of another form is never sent: its buy is no_data.
QUOTABLE = re.compile(r"[A-Z]+(\.[A-Z]+)?")


class RefusedPick(ValueError):
    """The model's pick is not a listed candidate; `complete_json` asks once more."""


class NoLLMClient(RuntimeError):
    """The runner was built without an LLM client."""


class CongressMirror(Strategy):
    id = "congress"
    slot = "picker"
    schedules = (monthly("pick", PICK_AT), market_days("mirror", MIRROR_AT), market_interval("checks", CHECK_MINUTES))

    def __init__(self, source=None, store=None):
        """`source`: a DisclosureSource (default the House Clerk); `store`: a CongressStore
        (default data/congress.db). Makes no request and creates no file."""
        self.source = HouseClerkSource() if source is None else source
        self.store = CongressStore() if store is None else store
        self.system_template = (HERE / "system.txt").read_text()
        self.prompt_template = (HERE / "prompt.txt").read_text()

    def run(self, context):
        if context.schedule == "pick":
            return self.pick(context)
        if context.schedule == "mirror":
            return self.mirror(context)
        if context.schedule == "checks":
            return self.checks(context)
        raise ValueError(f"unknown schedule {context.schedule!r}")

    @staticmethod
    def sizes(starting_cash):
        """(initial, add_15, add_20) in dollars, rounded down to cents."""
        initial = (starting_cash * INITIAL).quantize(CENT, ROUND_DOWN)
        return initial, (initial * ADD_15).quantize(CENT, ROUND_DOWN), (initial * ADD_20).quantize(CENT, ROUND_DOWN)

    # ---- members and the pick ----

    def candidates(self, day, now):
        """The CANDIDATES most active members for New York date `day`, ranked, with ids P1, P2, ..."""
        now = now.astimezone(UTC)
        filings = [f for f in self.store.filing_rows()
                   if f["first_seen_at"] <= now and day - timedelta(days=CANDIDATE_DAYS) <= f["filing_date"] <= day]
        rows = self.store.transaction_rows((f["source"], f["doc_id"]) for f in filings if f["status"] == PARSED)
        members = {}
        for f in sorted(filings, key=lambda f: (f["filing_date"], f["doc_id"])):
            members.setdefault(member_key(f), []).append(f)  # newest filing last
        ranked = []
        for key, mine in members.items():
            parsed = [f for f in mine if f["status"] == PARSED]
            stock = [{**t, "filing_date": f["filing_date"]} for f in parsed for t in rows.get((f["source"], f["doc_id"]), [])
                     if t["asset_type"] in MIRRORABLE and t["ticker"]]
            if not stock:
                continue
            trades = sorted((t for t in stock if t["transaction_type"] in SIDES), reverse=True,
                            key=lambda t: (t["transaction_date"], t["filing_date"], t["doc_id"], t["row_number"]))
            ranked.append({
                "key": key, "name": display_name(mine[-1]), "activity": len(stock), "parsed": len(parsed),
                "paper": sum(f["status"] == PAPER for f in mine),
                "purchases": sum(t["transaction_type"] == "purchase" for t in stock),
                "sales": sum(SIDES.get(t["transaction_type"]) == "sell" for t in stock),
                "newest": max(f["filing_date"] for f in mine), "trades": trades[:TRADES_SHOWN],
            })
        ranked.sort(key=lambda c: (-c["activity"], -c["parsed"], -c["newest"].toordinal(), c["key"][1], c["key"][2]))
        return [{"id": f"P{i}", **c} for i, c in enumerate(ranked[:CANDIDATES], start=1)]

    def pick(self, context):
        report = {"kind": "pick"}
        self._pick(context, _decision_time(context), report)
        context.report(report)
        return []

    def _pick(self, context, at, report):
        """One import, then one model pick; fills `report` as it goes.

        Raises NoLLMClient or an LLMError (other than both replies refused).
        """
        now = context.clock()
        report["decision_time"] = at.astimezone(UTC).isoformat()
        report["import"] = _summary(import_disclosures(self.source, self.store, now))
        candidates = self.candidates(at.astimezone(NEW_YORK).date(), now)
        previous = context.state.get("member")
        report["candidates"] = [{"id": c["id"], "member": _key_dict(c["key"]), "name": c["name"],
                                 "activity": c["activity"]} for c in candidates]
        report["previous"] = previous
        report["member"] = previous
        if not candidates:
            report["outcome"] = "no_candidates"
            return
        if context.llm is None:
            raise NoLLMClient("no LLM client: the runner was built without llm")
        initial, add_15, add_20 = self.sizes(context.account.starting_cash())
        prompt = self.prompt(at, previous, candidates, initial, add_15, add_20)
        refused = []  # (reply, reason), in the order validate saw them
        try:
            result = context.llm.complete_json(
                self.slot, fill(self.system_template, {}), prompt, _validator({c["id"] for c in candidates}, refused),
                competitor_id=context.competitor_id, run_id=context.run_id,
            )
        except InvalidReplyError:
            result = None  # both replies refused: keep the current member
        finally:
            for seq, (item, reason) in enumerate(refused):
                context.reject(seq, item, reason)
        if result is None:
            report["outcome"] = "refused"
            return
        chosen = {c["id"]: c for c in candidates}[result.data["member"].strip().upper()]
        reason = result.data.get("reason")
        member = {**_key_dict(chosen["key"]), "name": chosen["name"], "reason": reason if isinstance(reason, str) else None}
        context.state.set("member", member)
        context.state.set("pick_month", at.astimezone(NEW_YORK).strftime("%Y-%m"))
        same = previous is not None and _member_key(previous) == chosen["key"]
        report["outcome"] = "unchanged" if same else "picked"
        report["member"] = member

    def prompt(self, at, current, candidates, initial, add_15, add_20):
        """The filled prompt: identical inputs give identical text."""
        day = at.astimezone(NEW_YORK).date()
        return fill(self.prompt_template, {
            "decision_time": new_york_time(at),
            "current": "none" if current is None else f"{current['name']} ({current['state_district']})",
            "initial": usd(initial),
            "max_positions": number(MAX_POSITIONS),
            "check_minutes": number(CHECK_MINUTES),
            "hard_exit": percent(rules.HARD_EXIT),
            "add_20_at": percent(rules.ADD_20_AT),
            "add_20": usd(add_20),
            "add_15_at": percent(rules.ADD_15_AT),
            "add_15": usd(add_15),
            "stop_loss": percent(rules.STOP_LOSS),
            "trail_start": percent(rules.TRAIL_START),
            "trail_gap": percent(rules.TRAIL_GAP),
            "window_start": (day - timedelta(days=CANDIDATE_DAYS)).isoformat(),
            "window_end": day.isoformat(),
            "trades_shown": number(TRADES_SHOWN),
            "candidates": "\n\n".join(_candidate_text(c) for c in candidates),
        })

    # ---- daily mirror ----

    def mirror(self, context):
        account = context.account
        _ladders, mine = reconcile(context)
        held = {p["symbol"]: p for p in mine}
        closing = _closing(context, held)
        at = _decision_time(context)
        day = at.astimezone(NEW_YORK).date()
        report = {"kind": "mirror", "decision_time": at.astimezone(UTC).isoformat()}
        if context.state.get("pick_month") != at.astimezone(NEW_YORK).strftime("%Y-%m"):
            pick = report["pick"] = {}
            try:
                self._pick(context, at, pick)
            except (LLMError, NoLLMClient) as exc:  # the month's pick is tried again by the next mirror
                pick["outcome"] = "error"
                pick["error"] = type(exc).__name__
        member = context.state.get("member")
        report["member"] = member
        if member is None:
            report["outcome"] = "no_member"
            context.report(report)
            return []
        report["outcome"] = "mirrored"
        followed = _member_key(member)
        now = context.clock()
        report["import"] = _summary(import_disclosures(self.source, self.store, now))
        now = now.astimezone(UTC)
        processed = {tuple(k) for k in context.state.get("processed", [])}
        considered = [f for f in self.store.filing_rows()
                      if (f["source"], f["doc_id"]) not in processed and f["first_seen_at"] <= now]
        acted = sorted((f for f in considered if member_key(f) == followed
                        and day - timedelta(days=ACT_DAYS) <= f["filing_date"] <= day),
                       key=lambda f: (f["filing_date"], f["doc_id"]))
        rows = self.store.transaction_rows((f["source"], f["doc_id"]) for f in acted if f["status"] == PARSED)
        report["considered"] = len(considered)
        report["acted_on"] = len(acted)
        report["filings"] = [{"doc_id": f["doc_id"], "filing_date": f["filing_date"].isoformat(), "status": f["status"]}
                             for f in acted]

        trades = {tuple(k) for k in context.state.get("trades", [])}
        entries = []  # one report row per transaction of an acted-on parsed filing, in row order
        live = []  # (entry, transaction, filing, side) of rows past the skip and duplicate rules
        for f in acted:
            for t in rows.get((f["source"], f["doc_id"]), []):
                entry = _row_entry(t)
                entries.append(entry)
                skip = _skip(t)
                if skip is not None:
                    entry["outcome"] = skip
                    continue
                side = SIDES[t["transaction_type"]]
                trade = (*followed, t["ticker"], side, t["transaction_date"].isoformat())
                if trade in trades:
                    entry["outcome"] = "duplicate"
                    continue
                trades.add(trade)
                live.append((entry, t, f, side))
        deciding = {}  # ticker -> the row that decides it: latest traded date, then filing date, doc id, row
        for item in live:
            _entry, t, f, _side = item
            rank = (t["transaction_date"], f["filing_date"], t["doc_id"], t["row_number"])
            if t["ticker"] not in deciding or rank > deciding[t["ticker"]][0]:
                deciding[t["ticker"]] = (rank, item)
        decide = []
        for item in live:
            if deciding[item[1]["ticker"]][1] is item:
                decide.append(item)
            else:
                item[0]["outcome"] = "superseded"

        need = [t["ticker"] for _e, t, _f, side in decide
                if (side == "buy") != (t["ticker"] in held) and QUOTABLE.fullmatch(t["ticker"])]
        quotes = context.market_data.latest_quotes(need, ASSET_CLASS) if need else {}
        # Quote age at decision time: the import before may have taken minutes.
        fresh = set(decisions.fresh_symbols(quotes, need, ASSET_CLASS, context.clock(),
                                            account.stale_quote_seconds(ASSET_CLASS)))
        initial, _add_15, _add_20 = self.sizes(account.starting_cash())
        slip = Decimal(account.slippage_bps(ASSET_CLASS)) / 10000
        cash = account.cash()
        sells, buys = [], []
        for entry, t, _f, side in decide:
            symbol = t["ticker"]
            if side == "sell":
                if symbol not in held:
                    entry["outcome"] = "not_held"
                    continue
                if symbol not in closing:
                    closing.append(symbol)
                if symbol in fresh:
                    sells.append(Order(symbol, ASSET_CLASS, "sell", quantity=held[symbol]["quantity"]))
                    entry["outcome"] = "sell"
                else:
                    entry["outcome"] = "closing"  # left for the checks runs
                continue
            price = decisions.usable_price(quotes, symbol, ASSET_CLASS)
            if symbol in held:
                entry["outcome"] = "already_held"
            elif price is None:
                entry["outcome"] = "no_data"
            elif symbol not in fresh:
                entry["outcome"] = "stale_quote"
            elif len(held) + len(buys) >= MAX_POSITIONS:
                entry["outcome"] = "position_limit"
            elif cash - initial * len(buys) < initial:
                entry["outcome"] = "cash"
            elif (initial / (price * (1 + slip))).to_integral_value(ROUND_FLOOR) < 1:
                entry["outcome"] = "too_expensive"
            else:
                buys.append(Order(symbol, ASSET_CLASS, "buy", notional=initial))
                entry["outcome"] = "buy"

        context.state.set("pending", [
            {"order_key": f"{context.competitor_id}:{context.run_id}:{len(sells) + i}", "symbol": order.symbol,
             "kind": "entry"} for i, order in enumerate(buys)])
        processed.update((f["source"], f["doc_id"]) for f in considered)
        context.state.set("processed", [list(k) for k in sorted(processed)])
        context.state.set("trades", [list(k) for k in sorted(trades)])
        context.state.set("closing", closing)
        ordered = [(o, "mirror_sell") for o in sells] + [(o, "mirror_buy") for o in buys]
        report["rows"] = entries
        report["orders"] = [{"seq": seq, "symbol": o.symbol, "reason": reason}
                            for seq, (o, reason) in enumerate(ordered)]
        context.report(report)
        return [o for o, _reason in ordered]

    # ---- ladder checks ----

    def checks(self, context):
        ladders, mine = reconcile(context)
        closing = _closing(context, {p["symbol"] for p in mine})
        if not mine:
            return []
        _initial, add_15, add_20 = self.sizes(context.account.starting_cash())
        return ladder_checks(context, ladders, mine, add_15, add_20, set(closing))


def member_key(filing):
    """(source, state_district, last_name): one member, whatever the first name or suffix spelling."""
    return filing["source"], filing["state_district"], filing["last_name"]


def display_name(filing):
    return " ".join(part for part in (filing["first_name"], filing["last_name"], filing["suffix"]) if part)


def _member_key(member):
    return member["source"], member["state_district"], member["last_name"]


def _key_dict(key):
    return dict(zip(("source", "state_district", "last_name"), key, strict=True))


def _decision_time(context):
    return context.slot_at if context.slot_at is not None else context.clock()


def _closing(context, held):
    """The closing list without symbols no longer held; saved."""
    closing = [s for s in context.state.get("closing", []) if s in held]
    context.state.set("closing", closing)
    return closing


def _summary(summary):
    return {"new_filings": dict(summary.new_filings), "new_transactions": summary.new_transactions,
            "conflicts": summary.conflicts, "fetched": summary.fetched, "errors": list(summary.errors),
            "blocked": summary.blocked}


def _skip(t):
    """The skip outcome of a transaction (rules 1 to 5), or None when it can be mirrored."""
    if t["transaction_type"] == "exchange":
        return "exchange"
    if t["asset_type"] == "OP":
        return "option"
    if t["asset_type"] == "BA":
        return "cash_fund"
    if t["asset_type"] not in MIRRORABLE:
        return "not_stock"
    if not t["ticker"]:
        return "no_ticker"
    return None


def _row_entry(t):
    return {"doc_id": t["doc_id"], "row_number": t["row_number"], "owner": t["owner"], "ticker": t["ticker"],
            "asset_type": t["asset_type"], "transaction_type": t["transaction_type"],
            "traded": t["transaction_date"].isoformat(), "amount_low": t["amount_low"],
            "amount_high": t["amount_high"], "filing_status": t["filing_status"], "outcome": None}


def _amount(t):
    if t["amount_high"] is None:
        return f"over ${t['amount_low'] - 1:,}"
    return f"${t['amount_low']:,}-${t['amount_high']:,}"


def _candidate_text(c):
    lines = [f"{c['id']}: {c['name']} ({c['key'][1]})",
             (f"  filings: {c['parsed']} parsed, {c['paper']} paper; stock trades: {c['purchases']} purchases,"
              f" {c['sales']} sales; newest filing {c['newest'].isoformat()}"),
             "  newest trades:"]
    for t in c["trades"]:
        side = "purchase" if t["transaction_type"] == "purchase" else "sale"
        lines.append(f"  - {t['transaction_date'].isoformat()} {t['ticker']} {side} {_amount(t)}")
    return "\n".join(lines)


def _validator(ids, refused):
    """The `validate` callback: accepts only {"member": <listed id>}; records each refusal."""
    def validate(data):
        member = data.get("member") if isinstance(data, dict) else None
        if not isinstance(member, str):
            reason = "invalid_pick"
        elif member.strip().upper() in ids:
            return
        else:
            reason = "unknown_member"
        refused.append((data, reason))
        raise RefusedPick(f"pick refused: {reason}")
    return validate
