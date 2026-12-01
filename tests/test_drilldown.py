"""The graphical pages: axes, sparklines, bars, cards, drawdown and holdings charts, the symbol and trade
pages, the status health tiles and the run timeline (docs/LEADERBOARD.md)."""
import itertools
import json
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from blueprints.leaderboard import service
from blueprints.status import service as status_service
from engine import metrics
from engine.backup import backup
from engine.ledger import connect
from engine.season import init_season
from llm.usage import UsageStore
from marketdata.calendar import NEW_YORK
from tests.runner_fakes import ROOT, SEASON
from tests.test_leaderboard import FIXED_NOW, client, execute, html, seeded
from tests.test_status_page import Setup, card, text, utc
from tests.test_wheel_page import client as wheel_client
from tests.test_wheel_page import wheel_db

D = Decimal
IDS = [c.id for c in SEASON.competitors]


def query(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def insert(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        cursor = conn.execute(sql, params)
        conn.commit()
        return cursor.lastrowid
    finally:
        conn.close()


# ---- axes ----

def test_nice_step():
    assert service.nice_step(D(4)) == 1
    assert service.nice_step(D("4.01")) == 2
    assert service.nice_step(D(8)) == 2
    assert service.nice_step(D("8.4")) == 5
    assert service.nice_step(D(20)) == 5
    assert service.nice_step(D(21)) == 10
    assert service.nice_step(D("0.4")) == D("0.1")
    assert service.nice_step(D(2000)) == 500


def test_y_axis_rule():
    assert service.y_axis(D(99000), D(101000)) == (D(99000), D(101000), [D(n) for n in range(99000, 101001, 500)])
    assert service.y_axis(D(0), D(7)) == (D(0), D(8), [D(0), D(2), D(4), D(6), D(8)])
    assert service.y_axis(D(-3), D(13)) == (D(-5), D(15), [D(-5), D(0), D(5), D(10), D(15)])
    # low == high widens by max(|low| / 100, 1) first.
    assert service.y_axis(D(1), D(1)) == (D(0), D(2), [D(0), D("0.5"), D(1), D("1.5"), D(2)])
    bottom, top, ticks = service.y_axis(D(100000), D(100000))
    assert (bottom, top) == (D(99000), D(101000)) and len(ticks) == 5
    pairs = [(D(a), D(b)) for a, b in (("96874.39", "104200.00"), ("0.01", "0.02"), ("-5", "5"), ("123.45", "9876.5"),
                                         ("99999.99", "100000.01"), ("60660", "71760"), ("1", "1.9"), ("0", "0"))]
    for low, high in pairs:
        bottom, top, ticks = service.y_axis(low, high)
        step = ticks[1] - ticks[0]
        assert 3 <= len(ticks) <= 7, (low, high, ticks)
        assert bottom <= low and high <= top and ticks[0] == bottom and ticks[-1] == top
        assert all(b - a == step for a, b in itertools.pairwise(ticks))
        assert step.normalize().as_tuple().digits[0] in (1, 2, 5) and len(step.normalize().as_tuple().digits) == 1
        # The smallest such step: the next smaller 1, 2 or 5 step is below span / 4.
        span = (high - low) or 2 * max(abs(low) / 100, D(1))
        smaller = step * 2 / 5 if step.normalize().as_tuple().digits[0] == 5 else step / 2
        assert step >= span / 4 > smaller, (low, high, step)


def test_drawdown_axis():
    assert service.drawdown_axis(D(0)) == (D(-1), D(0), [D(-1), D("-0.5"), D(0)])
    assert service.drawdown_axis(D("3.2")) == (D(-4), D(0), [D(-4), D(-3), D(-2), D(-1), D(0)])
    assert [service._tick_pct(t, D("0.5")) for t in service.drawdown_axis(D(0))[2]] == ["1%", "0.5%", "0%"]


def test_x_ticks():
    first = datetime(2027, 1, 4, 21, tzinfo=UTC)
    ticks = service.x_ticks(first, first + timedelta(days=10))
    assert [label for _at, label in ticks] == ["2027-01-04", "2027-01-06", "2027-01-08", "2027-01-10", "2027-01-12",
                                               "2027-01-14"]
    assert service.x_ticks(first, first) == [(first, "2027-01-04")]
    # Ticks on the same New York date are dropped: 21:00 to 23:00 UTC is all 2027-01-04.
    assert service.x_ticks(first, first + timedelta(hours=2)) == [(first, "2027-01-04")]
    assert len(service.x_ticks(first, first + timedelta(days=2))) == 3


def test_chart_axes_and_hover_data():
    at = datetime(2027, 1, 4, 21, tzinfo=UTC)
    history = {"benchmark": [(at, D("100000.00")), (at + timedelta(days=2), D("101000.00"))],
               "competitors": {cid: [] for cid in IDS}}
    history["competitors"]["oversold"] = [(at + timedelta(days=1), D("99000.00"), False)]
    chart = service.chart(SEASON, history, ["oversold"], markets=True)
    assert [t["label"] for t in chart["y_ticks"]] == ["$99,000.00", "$99,500.00", "$100,000.00", "$100,500.00",
                                                      "$101,000.00"]
    assert [t["y"] for t in chart["y_ticks"]] == ["290.00", "220.00", "150.00", "80.00", "10.00"]
    assert chart["markets"] == ["stocks", "crypto", "options"]
    hover = chart["hover"]
    assert [t["label"] for t in hover["times"]] == ["2027-01-04 16:00 ET", "2027-01-05 16:00 ET", "2027-01-06 16:00 ET"]
    assert [t["x"] for t in hover["times"]] == ["10.00", "400.00", "790.00"]
    assert hover["lines"][0]["values"] == ["$100,000.00", "—", "$101,000.00"]
    assert hover["lines"][1] == {"id": "series-oversold", "label": f"{SEASON.competitors[9].name} (stocks)",
                                 "market": "stocks", "values": ["—", "$99,000.00", "—"]}
    assert service.chart(SEASON, history, ["oversold"])["markets"] == []


# ---- sparklines, bars and cards ----

def test_sparkline():
    at = datetime(2027, 1, 4, 21, tzinfo=UTC)
    assert service.sparkline([]) is None
    assert service.sparkline([(at, D(5))]) == {"points": None, "dot": ("40.00", "12.00")}
    assert service.sparkline([(at, D(1)), (at + timedelta(days=1), D(3)), (at + timedelta(days=2), D(2))]) == {
        "points": "3.00,21.00 40.00,3.00 77.00,12.00", "dot": None}
    assert service.sparkline([(at, D(1)), (at + timedelta(days=1), D(1))])["points"] == "3.00,12.00 77.00,12.00"


def rows(*returns, vs=None):
    return [{"competitor_id": f"c{i}", "name": f"C{i}", "market": "stocks", "return_pct": D(r),
             "vs_benchmark_pct": None if vs is None else D(vs[i]), "ai_cost_usd": D("0.0100"), "unpriced_calls": i}
            for i, r in enumerate(returns)]


def test_return_bars_scale_and_marker():
    bars = service.return_bars(rows("10", "-5"), {"return_pct": D("5")})
    assert (bars["zero"], bars["marker"], bars["marker_align"]) == ("33.33", "66.67", "middle")
    assert [(b["left"], b["width"], b["sign"]) for b in bars["bars"]] == [("33.33", "66.67", "up"), ("0.00", "33.33", "down")]
    # The benchmark widens the scale.
    bars = service.return_bars(rows("1", "2"), {"return_pct": D("-2")})
    assert (bars["zero"], bars["marker"]) == ("50.00", "0.00")
    assert [b["width"] for b in bars["bars"]] == ["25.00", "50.00"]
    # No benchmark: no marker.
    bars = service.return_bars(rows("2", "1"), {"return_pct": None})
    assert (bars["marker"], bars["zero"]) == (None, "0.00") and bars["bars"][0]["width"] == "100.00"
    # All zero: every bar has zero length.
    bars = service.return_bars(rows("0", "0"), {"return_pct": D("0")})
    assert [b["width"] for b in bars["bars"]] == ["0.00", "0.00"] and bars["marker"] == "0.00"
    assert [b["sign"] for b in bars["bars"]] == ["flat", "flat"]


def test_summary_cards():
    found = service.summary(rows("2", "1", "-1", vs=["1", "0", "-3"]), {"return_pct": D(1)}, FIXED_NOW)
    assert found["leader"]["competitor_id"] == "c0" and found["beating"] == 1 and found["competitors"] == 3
    assert found["cost"] == D("0.0300") and found["unpriced"] == 3
    none = service.summary(rows("0"), {"return_pct": None}, None)
    assert none["leader"] is None and none["beating"] is None and none["benchmark"] is None


def test_leaderboard_cards_bars_and_trends(tmp_path):
    season_file, db, season = seeded(tmp_path)
    page = html(client(db, season_file), "/")
    board = metrics.leaderboard(db, season)
    rows_ = board["competitors"]
    beating = sum(1 for r in rows_ if r["vs_benchmark_pct"] is not None and r["vs_benchmark_pct"] > 0)
    assert f'data-col="beating">{beating} of 10</p>' in page
    cost = sum((r["ai_cost_usd"] for r in rows_), D(0))
    unpriced = sum(r["unpriced_calls"] for r in rows_)
    assert unpriced > 0 and (f'data-col="total_cost"><span class="nowrap">{service.fmt_cost(cost)}</span>'
                             f' <span class="nowrap">({unpriced} unpriced)</span></p>') in page
    assert f'data-col="leader_return">{service.fmt_signed_pct(rows_[0]["return_pct"])}' in page
    assert f"S&amp;P 500 {service.fmt_signed_pct(board['benchmark']['return_pct'])}</span>" in page
    assert re.findall(r'data-bar="([^"]+)"', page) == [r["competitor_id"] for r in rows_]
    assert page.count('<svg class="spark"') == 11 and "<th>Trend</th>" in page
    assert page.count('class="spark-down"') == sum(1 for r in rows_ if r["return_pct"] < 0)
    for market in ("stocks", "crypto", "options"):
        assert f'<input type="checkbox" checked data-market="{market}">' in page
    data = json.loads(re.search(r'<script type="application/json" class="chart-data">(.*?)</script>', page)[1])
    history = metrics.series(db, season)
    times = {at for at, _v in history["benchmark"]} | {at for s in history["competitors"].values() for at, _v, _s in s}
    assert len(data["lines"]) == 11 and len(data["times"]) == len(times)


def test_empty_pages_show_each_empty_state(tmp_path):
    db = tmp_path / "season.db"
    init_season(db, SEASON)
    c = client(db, ROOT / "config" / "season.toml", datetime(2027, 2, 1, tzinfo=UTC))
    page = html(c, "/")
    assert "No snapshot yet" in page and 'data-col="benchmark_return">not started' in page
    assert 'data-col="beating">—' in page and "S&amp;P 500 not started" in page and "No snapshots yet" in page
    assert page.count("<td class=\"trend\">—</td>") == 11
    competitor = html(c, "/competitor/ai-claude-stocks")
    assert competitor.count("No snapshots yet") == 2 and "Holdings (at cost)" in competitor
    assert re.search(r'data-holding="cash">.*?\$100,000.00.*?100.00%', competitor, re.DOTALL)
    status = html(c, "/status")
    for line in ("No runs in the last 7 days", "No snapshot yet", "No runs yet", "No backup yet", "No model calls yet"):
        assert line in status, line


# ---- competitor page: drawdown and holdings ----

def test_drawdowns_match_max_drawdown():
    values = [D("100000"), D("99000"), D("101000"), D("95000"), D("102000")]
    found = service.drawdowns(D("100000"), values)
    assert found[0] == 0 and found[2] == 0
    assert max(found) == metrics.max_drawdown([10000000] + [int(v * 100) for v in values])


def test_drawdown_chart_deepest_equals_the_page(tmp_path):
    season_file, db, season = seeded(tmp_path)
    board = metrics.leaderboard(db, season)
    for row in board["competitors"]:
        page = service.competitor_page(db, season, row["competitor_id"], lambda: FIXED_NOW)
        depths = page["drawdown"]["depths"]
        assert metrics.pct(depths[row["competitor_id"]]) == row["max_drawdown_pct"]
        assert metrics.pct(depths["benchmark"]) == board["benchmark"]["max_drawdown_pct"]
    text_ = html(client(db, season_file), "/competitor/trailing-stop")
    assert "<h2>Drawdown</h2>" in text_ and 'id="drawdown-series-trailing-stop"' in text_
    assert re.search(r'<span style="top: [\d.]+%">0%</span>', text_)


def test_holdings_shares_order_and_shorts():
    positions = [
        {"symbol": "AAA", "asset_class": "stock", "quantity": D(1), "cost_basis": D("100.00")},
        {"symbol": "BBB", "asset_class": "crypto", "quantity": D("0.5"), "cost_basis": D("300.00")},
        {"symbol": "XYZ270125P00045000", "asset_class": "option", "quantity": D(-4), "cost_basis": D("-320.00")},
    ]
    found = service.holdings(D("200.00"), positions)
    assert [(b["symbol"], b["share"]) for b in found["bars"]] == [("BBB", D("50.00")), ("AAA", D("16.67")),
                                                                 (None, D("33.33"))]
    assert found["shorts"] == [{"symbol": "XYZ270125P00045000", "asset_class": "option", "premium": D("320.00")}]
    assert service.holdings(D(0), positions[2:]) == {"total": D(0), "bars": [], "shorts": found["shorts"]}


def test_wheel_holdings_list_shorts(tmp_path):
    season_file, db = wheel_db(tmp_path)
    page = html(wheel_client(db, season_file), "/competitor/wheel")
    assert "Short <a class=\"mono sym\" href=\"/competitor/wheel/symbol/option/XYZ270125P00045000\">" in page
    assert "premium received <span class=\"mono\">$320.00</span>" in page
    assert 'data-holding="QQQ"' in page and 'data-holding="cash"' in page
    assert "Values are at cost basis, not market value." in page


def test_competitor_page_links(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    page = html(client(db, season_file), "/competitor/ai-claude-crypto")
    fill_ids = [r[0] for r in query(db, "SELECT id FROM fills WHERE competitor_id = 'ai-claude-crypto'")]
    for fid in fill_ids:
        assert f'href="/competitor/ai-claude-crypto/trade/{fid}"' in page
    assert page.count('href="/competitor/ai-claude-crypto/symbol/crypto/BTC/USD"') == 2 + len(fill_ids)  # holding, position


# ---- symbol page ----

def add_fill(db, cid, symbol, asset_class, side="buy", price="10", quantity="2", pnl=None, at="2026-11-20T15:00:00+00:00"):
    order = insert(db, "INSERT INTO orders (order_key, competitor_id, symbol, asset_class, side, quantity, status,"
                   " created_at) VALUES (?, ?, ?, ?, ?, ?, 'filled', ?)",
                   (f"test:{symbol}:{asset_class}:{side}:{at}", cid, symbol, asset_class, side, quantity, at))
    return insert(db, "INSERT INTO fills (order_id, competitor_id, symbol, asset_class, side, quantity, price,"
                  " gross_cents, realized_pnl_cents, filled_at) VALUES (?, ?, ?, ?, ?, ?, ?, 2000, ?, ?)",
                  (order, cid, symbol, asset_class, side, quantity, price, pnl, at))


def test_symbol_page_keeps_asset_classes_apart(tmp_path):
    season_file, db, season = seeded(tmp_path)
    add_fill(db, "ai-claude-stocks", "AAPL", "crypto", "sell", pnl=-150)
    stock = service.symbol_page(db, season, "ai-claude-stocks", "stock", "AAPL", lambda: FIXED_NOW)
    crypto = service.symbol_page(db, season, "ai-claude-stocks", "crypto", "AAPL", lambda: FIXED_NOW)
    assert stock["counts"] == {"fills": 2, "buys": 1, "sells": 1, "closed": 1, "wins": 1}
    assert {t["asset_class"] for t in stock["trades"]} == {"stock"} and stock["position"]["asset_class"] == "stock"
    assert stock["realized"] > 0 and not stock["chart"]["empty"]
    assert crypto["counts"] == {"fills": 1, "buys": 0, "sells": 1, "closed": 1, "wins": 0}
    assert crypto["position"] is None and crypto["realized"] == D("-1.50") and crypto["chart"]["empty"]
    assert [t["filled_at"] for t in stock["trades"]] == sorted((t["filled_at"] for t in stock["trades"]), reverse=True)
    page = html(client(db, season_file), "/competitor/ai-claude-stocks/symbol/crypto/AAPL")
    assert "No open position" in page and "No prices yet" in page and 'data-col="realized">-$1.50' in page


def test_sub_dollar_prices_keep_their_places():
    t0 = datetime(2027, 1, 4, 21, tzinfo=UTC)
    fill = {"filled_at": (t0 + timedelta(days=1)).isoformat(), "price": D("0.16012345"), "side": "buy",
            "quantity": D(100)}
    chart = service.price_chart("DOGE/USD", [(t0, D("0.1523")), (t0 + timedelta(days=2), D("0.1687"))], [fill])
    labels = [t["label"] for t in chart["y_ticks"]]
    assert labels == ["$0.150", "$0.155", "$0.160", "$0.165", "$0.170"]
    assert len(set(labels)) == len(labels)
    assert chart["hover"]["lines"][0]["values"] == ["$0.1523", "$0.1687"]
    assert (chart["low_label"], chart["high_label"]) == ("$0.1523", "$0.1687")
    assert service.fmt_price(D("210.290000")) == "$210.29" and service.fmt_price(D("60000")) == "$60,000.00"
    # A value chart whose lines differ by one cent: every tick label is distinct and exact.
    history = {"benchmark": [(t0, D("100000.00")), (t0 + timedelta(days=1), D("100000.01"))],
               "competitors": {cid: [] for cid in IDS}}
    labels = [t["label"] for t in service.chart(SEASON, history, [])["y_ticks"]]
    assert labels == ["$100,000.000", "$100,000.005", "$100,000.010"]


def test_symbol_price_chart_reads_market_prices_only(tmp_path):
    season_file, db, season = seeded(tmp_path)
    quotes = query(db, "SELECT COUNT(*) FROM valuation_prices p JOIN valuations v ON v.id = p.valuation_id"
                       " WHERE symbol = 'KO' AND asset_class = 'stock' AND source IN ('quote', 'last_good')"
                       " AND v.status != 'missed'")[0][0]
    assert query(db, "SELECT COUNT(*) FROM valuation_prices WHERE symbol = 'KO' AND source = 'average_cost'")[0][0] == 0
    assert quotes >= 2
    vid = query(db, "SELECT MAX(valuation_id) FROM valuation_prices WHERE symbol = 'KO'")[0][0]
    execute(db, "UPDATE valuation_prices SET source = 'average_cost', price = '999999' WHERE valuation_id = ?"
                " AND symbol = 'KO'", (vid,))
    page = service.symbol_page(db, season, "trailing-stop", "stock", "KO", lambda: FIXED_NOW)
    chart = page["chart"]
    assert len(chart["hover"]["times"]) == quotes - 1 and chart["high"] < 999999
    assert len(chart["markers"]) == 2
    assert {m["classes"] for m in chart["markers"]} == {"marker-buy", "marker-sell"}
    text_ = html(client(db, season_file), "/competitor/trailing-stop/symbol/stock/KO")
    assert re.search(r'<circle class="marker marker-buy" cx="[\d.]+" cy="[\d.]+" r="6"><title>buy \d+ at [\d.]+ '
                     r'\d{4}-\d\d-\d\d \d\d:\d\d ET</title></circle>', text_)
    assert "<h2>Price</h2>" in text_ and "Momentum" not in text_


# ---- trade page ----

def test_trade_reason_equals_the_competitor_page(tmp_path):
    _season_file, db, season = seeded(tmp_path)
    for cid in IDS:
        for trade in service.competitor_page(db, season, cid, lambda: FIXED_NOW)["trades"]:
            page = service.trade_page(db, season, cid, trade["id"], lambda: FIXED_NOW)
            assert page["trade"]["reason"] == trade["reason"] and page["trade"]["schedule"] == trade["schedule"]


def test_trade_page_run_orders_and_model_reply(tmp_path):
    season_file, db, season = seeded(tmp_path)
    fid, order_id = query(db, "SELECT id, order_id FROM fills WHERE competitor_id = 'ai-claude-stocks'"
                              " AND symbol = 'AAPL' AND side = 'buy'")[0]
    run_id = query(db, "SELECT run_id FROM run_orders WHERE ledger_order_id = ?", (order_id,))[0][0]
    store = UsageStore(db, lambda: FIXED_NOW)
    try:
        store.record(competitor_id="ai-openai-stocks", run_id=str(run_id), slot="openai", provider="openai",
                     model="m", used_backup=False, attempt=1, outcome="ok", error=None, input_tokens=1,
                     output_tokens=1, latency_ms=1, cost_usd=None, system_prompt="s", prompt="p", reply="WRONG")
    finally:
        store.close()
    page = service.trade_page(db, season, "ai-claude-stocks", fid, lambda: FIXED_NOW)
    assert page["run"]["id"] == run_id and [o["this"] for o in page["orders"]] == [True, False]
    assert [c["outcome"] for c in page["calls"]] == ["provider_error", "ok"]
    assert [c["reason_source"] for c in page["calls"]] == [False, True]
    text_ = html(client(db, season_file), f"/competitor/ai-claude-stocks/trade/{fid}")
    assert "WRONG" not in text_ and "(sample prompt)" not in text_ and "(sample system prompt)" not in text_
    assert '<span class="badge badge-info">reason source</span>' in text_ and "No rejections" in text_
    assert '<span class="badge badge-info">this fill</span>' in text_ and "No reply" in text_
    assert 'data-col="reason">Services revenue keeps compounding and the pullback looks done.</p>' in text_
    assert 'href="/competitor/ai-claude-stocks/symbol/stock/AAPL"' in text_


def test_trade_page_rejections(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    fid, order_id = query(db, "SELECT id, order_id FROM fills WHERE competitor_id = 'oversold' AND side = 'buy'")[0]
    run_id = query(db, "SELECT run_id FROM run_orders WHERE ledger_order_id = ?", (order_id,))[0][0]
    insert(db, "INSERT INTO run_rejections (run_id, seq, item, reason) VALUES (?, 5, '{\"symbol\": \"ZZZ\"}', 'no quote')",
           (run_id,))
    text_ = html(client(db, season_file), f"/competitor/oversold/trade/{fid}")
    assert "No rejections" not in text_ and "no quote" in text_ and "{&#34;symbol&#34;: &#34;ZZZ&#34;}" in text_


def test_an_exit_sell_shows_its_reason_and_no_model_call(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    fid = query(db, "SELECT id FROM fills WHERE competitor_id = 'oversold' AND symbol = 'PFE' AND side = 'sell'")[0][0]
    text_ = html(client(db, season_file), f"/competitor/oversold/trade/{fid}")
    assert 'data-col="reason">exit: recovered</p>' in text_ and "No model call in this run" in text_
    assert '<dd data-col="schedule">exits</dd>' in text_


def test_settlement_and_no_run_fills(tmp_path):
    season_file, db = wheel_db(tmp_path)
    c = wheel_client(db, season_file)
    settle = query(db, "SELECT f.id FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.order_key LIKE 'settle:%'")
    assert len(settle) == 2
    for (fid,) in settle:
        text_ = html(c, f"/competitor/wheel/trade/{fid}")
        assert "No run: option settlement" in text_ and "Model reply" not in text_
        assert "assigned: QQQ put 90 expired 2027-01-08, close 85.00" in text_
    plain = query(db, "SELECT f.id FROM fills f JOIN orders o ON o.id = f.order_id WHERE o.order_key NOT LIKE 'settle:%'")
    text_ = html(c, f"/competitor/wheel/trade/{plain[0][0]}")
    assert "No run recorded" in text_ and "No run: option settlement" not in text_


# ---- not found ----

def test_not_found_cases(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    c = client(db, season_file)
    other = query(db, "SELECT id FROM fills WHERE competitor_id = 'oversold'")[0][0]
    for url in ("/competitor/nope/symbol/stock/AAPL", "/competitor/ai-claude-stocks/symbol/bond/AAPL",
                "/competitor/ai-claude-stocks/symbol/crypto/AAPL", "/competitor/ai-claude-stocks/symbol/stock/ZZZ",
                "/competitor/ai-claude-crypto/symbol/stock/BTC/USD", "/competitor/nope/trade/1",
                f"/competitor/ai-claude-stocks/trade/{other}", "/competitor/ai-claude-stocks/trade/99999",
                "/competitor/ai-claude-stocks/trade/abc"):
        page = html(c, url, 404)
        assert "Not found" in page and "Traceback" not in page
    assert html(c, f"/competitor/oversold/trade/{other}")


def test_new_pages_without_a_database_and_on_read_errors(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    missing = client(tmp_path / "none.db", season_file)
    for url in ("/competitor/oversold/symbol/stock/PFE", "/competitor/oversold/trade/1"):
        assert "No season database yet" in html(missing, url)
    execute(db, "PRAGMA user_version = 99")
    page = html(client(db, season_file), "/competitor/oversold/symbol/stock/PFE", 500)
    assert "error: database schema version is 99" in page


# ---- outside text ----

TOKEN = "y" * 250


def test_outside_text_is_escaped_surrogate_safe_and_wraps(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    bad = f"<b>bad</b> \\ud800 {TOKEN}"
    fid, order_id = query(db, "SELECT id, order_id FROM fills WHERE competitor_id = 'ai-claude-stocks'"
                              " AND symbol = 'AAPL' AND side = 'buy'")[0]
    run_id = query(db, "SELECT run_id FROM run_orders WHERE ledger_order_id = ?", (order_id,))[0][0]
    reply = json.dumps({"trades": [{"symbol": "AAPL", "action": "buy", "reason": f"model \ud800 {TOKEN}"}]},
                       ensure_ascii=True)
    execute(db, "UPDATE llm_calls SET reply = ? WHERE run_id = ? AND outcome = 'ok'", (reply, str(run_id)))
    execute(db, "UPDATE llm_calls SET error = ?, reply = ? WHERE run_id = ? AND outcome != 'ok'", (bad, bad, str(run_id)))
    execute(db, "UPDATE runs SET error = ? WHERE id = ?", (bad, run_id))
    insert(db, "INSERT INTO run_rejections (run_id, seq, item, reason) VALUES (?, 9, ?, ?)", (run_id, bad, bad))
    c = client(db, season_file)
    for url in ("/", "/status", "/competitor/ai-claude-stocks", "/competitor/ai-claude-stocks/symbol/stock/AAPL",
                f"/competitor/ai-claude-stocks/trade/{fid}"):
        page = html(c, url)
        assert "<b>bad" not in page, url
    trade = html(c, f"/competitor/ai-claude-stocks/trade/{fid}")
    assert trade.count("&lt;b&gt;bad&lt;/b&gt; \\ud800") == 5  # run error, rejection item and reason, call error, reply
    assert f"model \\ud800 {TOKEN}" in trade
    assert f"model \\ud800 {TOKEN}" in html(c, "/competitor/ai-claude-stocks/symbol/stock/AAPL")
    css = (ROOT / "static" / "css" / "base.css").read_text()
    assert re.search(r"\.reply \{\n  white-space: pre-wrap;\n  overflow-wrap: anywhere;", css)
    assert re.search(r"\.sym-head,\n\.reason-text \{\n  overflow-wrap: anywhere;", css)
    assert re.search(r"\.error-line \{[^}]*overflow-wrap: anywhere;", css)


def test_a_long_symbol_wraps_and_a_real_one_never_breaks():
    assert service.token_class("XYZ270125P00045000") == "sym"
    assert service.token_class("x" * 41) == "sym long"
    css = (ROOT / "static" / "css" / "base.css").read_text()
    assert ".sym {\n  white-space: nowrap;" in css
    assert re.search(r"\.sym\.long,\s*table\.data td\.sym\.long\s*\{\s*white-space: normal;\s*overflow-wrap: anywhere;", css)


def test_chart_data_is_written_with_text_content_only():
    chart = (ROOT / "templates" / "leaderboard" / "_chart.html").read_text()
    assert "innerHTML" not in chart and "textContent" in chart
    # The tooltip closes on blur and on a tap or click outside the plot (touch has no pointerleave or Escape).
    assert 'plot.addEventListener("blur", hide);' in chart
    assert 'document.addEventListener("pointerdown", function (e) { if (current >= 0 && !plot.contains(e.target))' in chart
    css = (ROOT / "static" / "css" / "base.css").read_text()
    assert re.search(r"\.chart-tip \{[^}]*width: max-content;[^}]*overflow-wrap: break-word;", css)
    assert re.search(r"\.chart-tip,\s*\.chart-tip\.tip-left \{\s*top: calc\(100% \+ 26px\);\s*left: 0 !important;", css)
    assert '<script type="application/json" class="chart-data">{{ chart.hover|tojson }}</script>' in chart


def test_templates_and_service_keep_the_rules():
    for cmd in (["grep", "-rnE", r"float\(|import math", "blueprints/"],
                ["grep", "-rnE", r"#[0-9A-Fa-f]{3,6}\b", "templates"],
                ["grep", "-rnE", r"<script[^>]+src=|<link[^>]+https?://|<button|<form", "templates/"]):
        assert subprocess.run(cmd, check=False, cwd=ROOT, capture_output=True, text=True).stdout == "", cmd


# ---- status: health tiles ----

def tile(html_, name):
    match = re.search(rf'<a class="card tile tile-(\w+)" href="(#[\w-]+)" data-tile="{name}">(.*?)</a>', html_, re.DOTALL)
    return match[1], match[2], text(match[3])


def test_health_tiles_link_to_their_cards(tmp_path):
    s = Setup(tmp_path)
    page = s.page()
    links = {name: tile(page, name)[1] for name in ("worker", "snapshots", "runs", "backups", "data", "models")}
    assert set(links.values()) == {"#worker", "#runs", "#errors", "#backups", "#data-failures", "#model-failures"}
    for anchor in links.values():
        assert f'id="{anchor[1:]}"' in page
    assert page.index('class="tiles health"') < page.index('id="worker"')


def test_worker_and_backup_tiles(tmp_path):
    s = Setup(tmp_path)
    assert tile(s.page(), "worker")[0] == "warning" and tile(s.page(), "backups")[0] == "warning"  # stopped, overdue
    s.heartbeat.write_text(f"{utc(s.now - timedelta(seconds=30))} 4242\n")
    assert tile(s.page(), "worker")[:1] == ("success",)
    s.heartbeat.write_text(f"{utc(s.now - timedelta(seconds=61))} 4242\n")
    assert tile(s.page(), "worker")[0] == "danger"
    backup(s.db, s.season_file, s.season, s.now - timedelta(hours=2))
    assert tile(s.page(), "backups") == ("success", "#backups", "Backups 2027-01-08 14:31 ET")
    (tmp_path / "pre").mkdir()
    pre = Setup(tmp_path / "pre", datetime(2026, 12, 20, 12, 0, tzinfo=NEW_YORK))
    assert tile(pre.page(), "backups") == ("muted", "#backups", "Backups No backup yet")


def test_backup_error_tile(tmp_path):
    s = Setup(tmp_path)
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "2027-20270107T220000Z.db").write_bytes(b"x")
    (folder / "2027-20270107T220000Z.toml").mkdir()
    assert tile(s.page(), "backups")[0] == "danger"


def test_snapshot_tile(tmp_path):
    s = Setup(tmp_path)
    s.tables()
    tone, _href, line = tile(s.page(), "snapshots")
    assert tone == "danger" and line == "Snapshots Overdue 2027-01-08 16:00 ET"  # 31 minutes late
    s.valuation(datetime(2027, 1, 8, 16, 0, tzinfo=NEW_YORK), "stale")
    assert tile(s.page(), "snapshots") == ("warning", "#runs", "Snapshots 2027-01-08 16:00 ET stale")
    s.execute("UPDATE valuations SET status = 'ok'")
    assert tile(s.page(), "snapshots")[0] == "success"
    (tmp_path / "pre").mkdir()
    pre = Setup(tmp_path / "pre", datetime(2027, 1, 1, 12, 0, tzinfo=NEW_YORK))
    assert tile(pre.page(), "snapshots") == ("muted", "#runs", "Snapshots No snapshot yet")


def test_runs_tile_window_edges(tmp_path):
    s = Setup(tmp_path)
    s.tables()
    assert tile(s.page(), "runs") == ("success", "#errors", "Runs (24 h) 0 error or interrupted · 0 missed")
    outside = s.now - timedelta(hours=24, microseconds=1)
    s.run("oversold", "stops", None, "error", "old", created_at=outside)
    s.run("oversold", "stops", None, "missed", created_at=outside)
    assert tile(s.page(), "runs")[0] == "success"
    s.run("wheel", "checks", None, "missed", created_at=s.now - timedelta(hours=24))
    assert tile(s.page(), "runs") == ("warning", "#errors", "Runs (24 h) 0 error or interrupted · 1 missed")
    s.run("wheel", "checks", None, "interrupted", created_at=s.now)
    assert tile(s.page(), "runs") == ("danger", "#errors", "Runs (24 h) 1 error or interrupted · 1 missed")
    s.run("wheel", "checks", None, "error", created_at=s.now + timedelta(seconds=1))  # after the page clock
    assert tile(s.page(), "runs")[2] == "Runs (24 h) 1 error or interrupted · 1 missed"


def test_data_failures_tile_window_edges(tmp_path):
    s = Setup(tmp_path)
    s.tables()
    old = s.run("oversold", "stops", None, "ok", created_at=s.now - timedelta(hours=24, seconds=1))
    s.order(old, 0, "AAPL", "missing_quote")
    s.valuation(s.now - timedelta(hours=24, seconds=1), "missed")
    assert tile(s.page(), "data") == ("success", "#data-failures", "Data failures (24 h) 0 orders · 0 snapshots")
    new = s.run("oversold", "stops", None, "ok", created_at=s.now - timedelta(hours=24))
    s.order(new, 0, "AAPL", "stale_quote")
    s.order(new, 1, "MSFT", "insufficient_cash")
    s.valuation(s.now - timedelta(hours=1), "stale")
    assert tile(s.page(), "data") == ("warning", "#data-failures", "Data failures (24 h) 1 orders · 1 snapshots")


def test_model_failures_tile_window_edges(tmp_path):
    s = Setup(tmp_path)
    s.tables()
    now = s.now
    s.now = now - timedelta(hours=24, microseconds=1)
    s.call("ai-claude-stocks", "claude", "provider_error", "old")
    s.now = now - timedelta(hours=24)
    s.call("ai-claude-stocks", "claude", "ok")
    s.now = now
    assert tile(s.page(), "models") == ("success", "#model-failures", "Model failures (24 h) 0 failed of 1 calls")
    s.call("ai-claude-stocks", "claude", "invalid_reply", "bad")
    assert tile(s.page(), "models") == ("warning", "#model-failures", "Model failures (24 h) 1 failed of 2 calls")


def test_the_windows_read_the_repeated_hour_like_utc(tmp_path):
    # 2026-11-01 01:30 New York happens twice: each must give what the same instant in UTC gives.
    s = Setup(tmp_path)
    s.tables()
    for hours in (-24, -23, 0):
        at = datetime(2026, 11, 1, 6, 30, tzinfo=UTC) + timedelta(hours=hours)
        s.run("oversold", "stops", at, "error", "x")
    s.run("wheel", "checks", datetime(2026, 10, 25, 5, 0, tzinfo=UTC), "ok")
    state = ({"state": "stopped"}, {"latest": None}, {"error": None, "overdue": False, "at": None})
    with closing(connect(s.db)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for fold in (0, 1):
            local = datetime(2026, 11, 1, 1, 30, fold=fold, tzinfo=NEW_YORK)
            assert (status_service.health(conn, tables, s.season, local, *state)
                    == status_service.health(conn, tables, s.season, local.astimezone(UTC), *state))
            assert (status_service.timeline(conn, tables, s.season, local)
                    == status_service.timeline(conn, tables, s.season, local.astimezone(UTC)))


# ---- status: run timeline ----

def test_run_timeline_window_and_marks(tmp_path):
    s = Setup(tmp_path)
    s.tables()
    s.run("oversold", "stops", s.now - timedelta(days=7, microseconds=1), "ok")  # just outside
    s.run("oversold", "stops", s.now - timedelta(days=7), "error", "boom")  # the left edge
    s.run("wheel", "checks", None, "missed", created_at=s.now - timedelta(days=1))
    manual = s.run("ai-claude-stocks", "decide", None, "ok", created_at=s.now)  # manual: by created time
    s.execute("UPDATE runs SET trigger = 'manual', dry_run = 1 WHERE id = ?", (manual,))
    s.run("trailing-stop", "checks", s.now - timedelta(days=2), "running", created_at=s.now - timedelta(days=10))
    page = s.page()
    timeline = card(page, "timeline")
    marks = re.findall(r'<svg class="run-mark mark-(\w+)( hollow)?" style="left: ([\d.]+)%" viewBox="0 0 10 10"'
                       r' data-status="(\w+)"><title>([^<]+)</title>', timeline)
    assert marks == [
        ("success", " hollow", "100.00", "ok", "ai-claude-stocks decide 2027-01-08 16:31 ET ok dry run"),
        ("info", "", "71.43", "running", "trailing-stop checks 2027-01-06 16:31 ET running"),
        ("warning", "", "85.71", "missed", "wheel checks 2027-01-07 16:31 ET missed"),
        ("danger", "", "0.00", "error", "oversold stops 2027-01-01 16:31 ET error"),
    ]
    labels = re.findall(r'<span class="[^"]*" style="left: ([\d.]+)%">(\d\d-\d\d)</span>', timeline)
    assert [label for _left, label in labels] == ["01-02", "01-03", "01-04", "01-05", "01-06", "01-07", "01-08"]
    assert labels[0][0] == "4.45"  # 7 h 29 min after the window start
    assert '<span class="now-label">now</span>' in timeline
    assert re.findall(r'data-lane="([^"]+)"', timeline) == IDS
    assert page.index('id="runs"') < page.index('id="timeline"') < page.index('id="backups"')


def test_timeline_paints_failures_on_top_of_dense_ok_runs(tmp_path):
    s = Setup(tmp_path)
    s.tables()
    first = s.now - timedelta(days=2)
    for i in range(300):  # a 5-minute schedule: marks overlap
        status = {100: "error", 101: "missed", 102: "running"}.get(i, "ok")
        s.run("wheel", "checks", first + timedelta(minutes=5 * i), status, "x" if status == "error" else None)
    with closing(connect(s.db)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        lane = next(lane for lane in status_service.timeline(conn, tables, s.season, s.now)["lanes"]
                    if lane["competitor_id"] == "wheel")
    assert [m["status"] for m in lane["marks"][-3:]] == ["running", "missed", "error"]
    assert {m["status"] for m in lane["marks"][:-3]} == {"ok"} and len(lane["marks"]) == 300


def test_timeline_day_labels_near_the_ends(tmp_path):
    # 00:20 ET: the last midnight is 20 minutes before `now`; 23:50 ET: the first is 10 minutes after the start.
    for now, hidden, start in ((datetime(2027, 1, 8, 0, 20, tzinfo=NEW_YORK), "01-08", None),
                               (datetime(2027, 1, 8, 23, 50, tzinfo=NEW_YORK), None, "01-02")):
        (tmp_path / str(now.hour)).mkdir()
        s = Setup(tmp_path / str(now.hour), now)
        s.tables()
        s.run("wheel", "checks", now - timedelta(hours=1), "ok")
        timeline = card(s.page(), "timeline")
        shown = re.findall(r'<span class="([^"]*)" style="left: [\d.]+%">(\d\d-\d\d)</span>', timeline)
        assert hidden is None or hidden not in [label for _c, label in shown]
        if start:
            assert shown[0] == ("start wide-only", start)  # left-aligned; left out on a narrow track
        assert all("start" not in c for c, _l in shown[1:])
    with closing(connect(s.db)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        late = status_service.timeline(conn, tables, s.season, datetime(2027, 1, 8, 12, 0, tzinfo=NEW_YORK))["ticks"]
    assert (late[-1]["label"], late[-1]["label_shown"], late[-1]["narrow_shown"]) == ("01-08", True, False)
    css = (ROOT / "static" / "css" / "base.css").read_text()
    assert re.search(r"@media \(max-width: 900px\) \{\s*\.lane-ticks \.wide-only \{\s*display: none;", css)


def test_timeline_day_label_flags_at_each_time_of_day(tmp_path):
    # A label shown on a narrow track is never left-aligned, so neighbouring centred labels keep their gap.
    s = Setup(tmp_path)
    s.tables()
    with closing(connect(s.db)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for hour, minute in ((0, 20), (9, 30), (17, 30), (20, 0), (23, 50)):
            now = datetime(2027, 1, 8, hour, minute, tzinfo=NEW_YORK)
            ticks = status_service.timeline(conn, tables, s.season, now)["ticks"]
            for t in ticks:
                left = D(t["left"])
                assert t["start"] == (left < 4)
                assert t["label_shown"] == (left <= 93)
                assert t["narrow_shown"] == (4 <= left <= 85), (now, t)
            assert all(not t["start"] for t in ticks if t["narrow_shown"])
        first = status_service.timeline(conn, tables, s.season, datetime(2027, 1, 8, 23, 50, tzinfo=NEW_YORK))["ticks"][0]
    assert (first["label"], first["start"], first["narrow_shown"]) == ("01-02", True, False)


def test_run_timeline_empty(tmp_path):
    s = Setup(tmp_path)
    s.tables()
    s.run("oversold", "stops", s.now - timedelta(days=8), "ok")
    assert "No runs in the last 7 days" in card(s.page(), "timeline")


def test_the_sample_timeline_shows_error_missed_and_dry_runs(tmp_path):
    season_file, db, _season = seeded(tmp_path)
    timeline = card(html(client(db, season_file), "/status"), "timeline")
    assert 'class="run-mark mark-danger"' in timeline and 'class="run-mark mark-warning"' in timeline
    assert re.search(r'class="run-mark mark-success hollow"[^>]*><title>ai-claude-stocks decide [^<]+ ok dry run</title>',
                     timeline)
