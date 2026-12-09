"""Economy at a glance: sources, store, glance, read, sparklines, render, pipeline.

Fixtures are small samples in each source's real format (checked against the live
sources on 2026-12-08): the Treasury yield-curve CSV, the Fed H.10 CSV with its label
rows and ``ND``, the EIA gas/diesel RSS item, and BLS v2 JSON with ``-`` and ``M13``.
HTTP goes through ``httpx.MockTransport``; nothing here touches the network.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.db import Database
from src.economy import glance as gl
from src.economy import run as er
from src.economy import sources as src
from src.economy.glance import build_glance, build_indicators, build_read, sentence
from src.economy.sources import (
    SourceError,
    get_limited,
    load_economy_config,
    parse_bls,
    parse_eia_gasoline,
    parse_fed_h10_csv,
    parse_treasury_csv,
    treasury_years,
    twelve_month_changes,
)

TODAY = date(2026, 12, 8)
CFG = load_economy_config()

# --- fixtures in the real formats --------------------------------------------------

TREASURY_HEADER = (
    'Date,"1 Mo","1.5 Month","2 Mo","3 Mo","4 Mo","6 Mo","1 Yr","2 Yr","3 Yr","5 Yr",'
    '"7 Yr","10 Yr","20 Yr","30 Yr"'
)


def business_days(end: date, back: int) -> list[date]:
    days = [end - timedelta(days=i) for i in range(back + 1)]
    return [d for d in days if d.weekday() < 5]


def treasury_csv(rows: dict[date, tuple[str, str]], header: str = TREASURY_HEADER) -> str:
    """rows: day -> (2 Yr, 10 Yr) cells; newest first like the real file."""
    lines = [header]
    for d in sorted(rows, reverse=True):
        two, ten = rows[d]
        lines.append(
            f"{d:%m/%d/%Y},4.29,4.32,4.36,4.37,4.47,4.54,4.71,{two},4.81,4.85,4.92,{ten},5.42,5.38"
        )
    return "\n".join(lines) + "\n"


def fed_csv(rows: dict[date, str], column: str = "JRXWTFB_N.B") -> str:
    head = [
        '"Series Description","Broad Dollar Index -- Nominal, Daily","Major Dollar Index -- '
        'Nominal, Daily","OITP Dollar Index -- Nominal, Daily"',
        '"Unit:","Number","Number","Number"',
        '"Multiplier:","1","1","1"',
        '"Currency:","NA","NA","NA"',
        '"Unique Identifier: ","H10/H10/JRXWTFB_N.B","H10/H10/JRXWTFN_N.B","H10/H10/JRXWTFO_N.B"',
        f'"Time Period","{column}","JRXWTFN_N.B","JRXWTFO_N.B"',
    ]
    body = [f"{d.isoformat()},{v},115.0979,129.5935" for d, v in sorted(rows.items())]
    return "\n".join(head + body) + "\n"


def eia_rss(day: date = date(2026, 12, 7), us: str = "3.464", items: int = 1) -> bytes:
    item = f"""      <item>\r
         <title>Data For {day:%m/%d/%y}</title>\r
         <link>http://www.eia.gov/petroleum/gasdiesel/</link>\r
         <pubDate>Tue, 08 Dec 2026 08:45:43 EST</pubDate>\r
         <description><![CDATA[<br/>\t\t\r
\t\tSummary Excerpt:\t\t\t \t<br/>\r
\t\tRegular Gasoline Retail Price\t<br/>\r
\t\t(Dollars per Gallon)\t \t\t\t<br/>\r
\t\t{us}  .. U.S.  \t\t\t\t<br/>\r
\t\t3.425  ... East Coast  \t\t<br/>\r
\t\t3.166 ... Midwest\t\t\t<br/>\r
\t\t <br/>\r
\t\tOn-Highway Diesel Fuel Retail Price  <br/>\r
\t\t (Dollars  per Gallon) \t\t\t<br/>\r
\t\t5.286  .. U.S.  \t\t\t\t<br/>\r
\t\t5.327  ... East Coast  \t\t]]></description>\r
      </item>\r
"""
    return (
        '<?xml version="1.0" encoding="ISO-8859-1" ?>\r\n<rss version="2.0">\r\n<channel>\r\n'
        "<title>EIA: Gasoline and Diesel Fuel Update</title>\r\n"
        + item * items
        + "</channel>\r\n</rss>\r\n"
    ).encode("latin-1")


def bls_json(series: str, months: dict[tuple[int, int], str], status="REQUEST_SUCCEEDED") -> str:
    data = [
        {"year": str(y), "period": f"M{m:02d}", "periodName": "x", "value": v, "footnotes": [{}]}
        for (y, m), v in sorted(months.items(), reverse=True)
    ]
    data.insert(0, {"year": "2026", "period": "M13", "value": "999.0", "footnotes": [{}]})
    return json.dumps(
        {
            "status": status,
            "responseTime": 19,
            "message": [],
            "Results": {"series": [{"seriesID": series, "data": data}]},
        }
    )


def cpi_months(end: tuple[int, int] = (2026, 10), n: int = 36, start: float = 300.0):
    """n months of a CPI-like index rising 0.25% a month, newest *end*."""
    y, m = end
    out = {}
    for i in range(n):
        out[(y, m)] = f"{start * 1.0025 ** (n - i):.3f}"
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out


def live_like_routes(today: date = TODAY) -> dict[str, Any]:
    """Host/path -> body for every source, consistent with *today*."""
    days = business_days(today, 70)
    treasury = {
        d: (f"{4.70 + i * 0.002:.2f}", f"{4.90 + i * 0.002:.2f}")
        for i, d in enumerate(reversed(days))
    }
    dollar_days = business_days(today - timedelta(days=4), 56)
    dollar = {d: f"{120 + i * 0.1:.4f}" for i, d in enumerate(reversed(dollar_days))}
    dollar[dollar_days[3]] = "ND"
    unemployment = {(2026, m): f"{3.9 + m * 0.01:.1f}" for m in range(1, 12)}
    return {
        "treasury": treasury_csv(treasury),
        "fed": fed_csv(dollar),
        "eia": eia_rss(today - timedelta(days=1)),
        "CUUR0000SA0": bls_json("CUUR0000SA0", cpi_months()),
        "CUSR0000SA0": bls_json("CUSR0000SA0", cpi_months(start=301.0)),
        "LNS14000000": bls_json("LNS14000000", unemployment),
    }


class Router:
    """A MockTransport handler serving the four sources; records every request."""

    def __init__(self, routes: dict[str, Any], fail: set[str] = frozenset()):
        self.routes = routes
        self.fail = set(fail)
        self.requests: list[httpx.URL] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url)
        host, path = request.url.host, request.url.path
        if host == "home.treasury.gov":
            key = "treasury"
        elif host == "www.federalreserve.gov":
            key = "fed"
        elif host == "www.eia.gov":
            key = "eia"
        elif host == "api.bls.gov":
            key = path.rsplit("/", 1)[-1]
        else:
            return httpx.Response(404)
        if key in self.fail:
            return httpx.Response(503, text="unavailable")
        body = self.routes[key]
        return httpx.Response(200, content=body if isinstance(body, bytes) else body.encode())

    def hits(self, host: str) -> int:
        return sum(1 for u in self.requests if u.host == host)


def client_for(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "eco.sqlite")
    database.connect()
    yield database
    database.close()


async def run_once(db, router: Router, today: date = TODAY):
    run = er.EconomyRun()
    async with client_for(router) as client:
        block = await er.run_economy(db, client, today, run)
    return block, run


# --- stored-row helpers for pure glance tests ---------------------------------------


def rows(points: list[tuple[date, float]], first_seen: str = "2026-01-01") -> list[dict]:
    return [{"date": d.isoformat(), "value": v, "first_seen": first_seen} for d, v in points]


def daily_points(end: date, latest: float, base: float, back: int = 45) -> list[tuple[date, float]]:
    days = sorted(set(business_days(end, back)) | {end})  # *end* even on a weekend
    return [(d, base) for d in days[:-1]] + [(days[-1], latest)]


def weekly_points(end: date, latest: float, base: float, n: int = 13) -> list[tuple[date, float]]:
    days = [end - timedelta(weeks=i) for i in range(n)][::-1]
    return [(d, base) for d in days[:-1]] + [(days[-1], latest)]


def monthly_rows(latest_month: date, latest: float, prev: float, new_today: bool = False):
    out = []
    d = latest_month
    for i in range(14):
        v = latest if i == 0 else prev if i == 1 else prev
        seen = TODAY.isoformat() if (i == 0 and new_today) else "2026-01-01"
        out.append({"date": d.isoformat(), "value": v, "first_seen": seen})
        d = gl._prev_month(d)
    return sorted(out, key=lambda r: r["date"])


def stored_all(**over) -> dict[str, list[dict]]:
    """Every indicator with fresh data; *over* replaces series rows."""
    data = {
        "treasury_10y": rows(daily_points(TODAY, 5.01, 4.89)),
        "treasury_2y": rows(daily_points(TODAY, 4.83, 4.83)),
        "dollar_broad": rows(daily_points(TODAY - timedelta(days=4), 121.0, 121.0)),
        "gasoline_regular": rows(weekly_points(TODAY - timedelta(days=1), 3.46, 3.46)),
        "cpi_12m": monthly_rows(date(2026, 11, 1), 2.9, 2.9),
        "LNS14000000": monthly_rows(date(2026, 11, 1), 4.0, 4.0),
    }
    data.update(over)
    return {k: v for k, v in data.items() if v is not None}


def by_key(indicators):
    return {i["key"]: i for i in indicators}


# === parsers ========================================================================


def test_treasury_parses_by_column_name_and_skips_empty_cells():
    csv_text = treasury_csv({date(2026, 12, 8): ("4.83", "5.01"), date(2026, 12, 7): ("", "5.00")})
    out = parse_treasury_csv(csv_text, ["2 Yr", "10 Yr"])
    assert out["10 Yr"] == [("2026-12-08", 5.01), ("2026-12-07", 5.0)]
    assert out["2 Yr"] == [("2026-12-08", 4.83)]


def test_treasury_reordered_columns_still_read_by_name():
    text = 'Date,"10 Yr","2 Yr"\n12/08/2026,5.01,4.83\n'
    out = parse_treasury_csv(text, ["2 Yr", "10 Yr"])
    assert out == {"2 Yr": [("2026-12-08", 4.83)], "10 Yr": [("2026-12-08", 5.01)]}


def test_treasury_renamed_column_is_refused():
    text = treasury_csv(
        {date(2026, 12, 8): ("4.83", "5.01")}, TREASURY_HEADER.replace('"10 Yr"', '"10 Year"')
    )
    with pytest.raises(SourceError, match="10 Yr"):
        parse_treasury_csv(text, ["2 Yr", "10 Yr"])


def test_fed_h10_parses_by_series_column_and_skips_nd():
    text = fed_csv(
        {date(2026, 10, 12): "ND", date(2026, 10, 13): "121.4433", date(2026, 10, 14): ""}
    )
    assert parse_fed_h10_csv(text, "JRXWTFB_N.B") == [("2026-10-13", 121.4433)]


def test_fed_h10_renamed_column_is_refused():
    text = fed_csv({date(2026, 10, 13): "121.4433"}, column="JRXWTFB_X.B")
    with pytest.raises(SourceError, match="JRXWTFB_N.B"):
        parse_fed_h10_csv(text, "JRXWTFB_N.B")


def test_fed_h10_without_header_row_is_refused():
    with pytest.raises(SourceError):
        parse_fed_h10_csv("2026-10-13,121.4433\n", "JRXWTFB_N.B")


def test_eia_reads_the_us_regular_row_not_diesel():
    assert parse_eia_gasoline(eia_rss()) == [("2026-12-07", 3.464)]


@pytest.mark.parametrize(
    "body",
    [
        eia_rss(items=2),
        eia_rss(items=0),
        eia_rss().replace(b".. U.S.", b".. US total"),
        eia_rss().replace(b"Regular Gasoline Retail Price", b"Premium Gasoline Retail Price"),
        eia_rss().replace(b"3.464", b"-"),
    ],
    ids=["two-items", "no-item", "renamed-row", "renamed-table", "dash"],
)
def test_eia_changed_format_is_refused(body):
    with pytest.raises(SourceError):
        parse_eia_gasoline(body)


def test_bls_skips_dash_and_m13_and_reads_by_series_id():
    text = bls_json("LNS14000000", {(2026, 11): "4.0", (2026, 10): "-", (2026, 9): "4.2"})
    assert parse_bls(text, "LNS14000000") == [("2026-11-01", 4.0), ("2026-09-01", 4.2)]


def test_bls_other_series_or_refusal_is_an_error():
    with pytest.raises(SourceError):
        parse_bls(bls_json("LNS14000000", {(2026, 11): "4.0"}), "CUUR0000SA0")
    with pytest.raises(SourceError, match="REQUEST_NOT_PROCESSED"):
        parse_bls(
            bls_json("LNS14000000", {(2026, 11): "4.0"}, status="REQUEST_NOT_PROCESSED"),
            "LNS14000000",
        )


def test_twelve_month_change_needs_the_month_a_year_earlier():
    points = [("2025-09-01", 300.0), ("2026-09-01", 309.0), ("2026-10-01", 310.0)]
    # October 2025 is missing (BLS '-'), so October 2026 gets no figure.
    assert twelve_month_changes(points) == [("2026-09-01", 3.0)]


def test_tag_regex_is_linear_on_hostile_input():
    started = time.perf_counter()
    src._description_lines("<" * 200_000 + "a" * 200_000)
    assert time.perf_counter() - started < 1.0


# === guarded HTTP ===================================================================


async def test_html_error_page_with_status_200_drops_every_source(db):
    page = "<!DOCTYPE html><html><body>Service temporarily unavailable</body></html>"
    routes = {k: page for k in live_like_routes()}
    block, run = await run_once(db, Router(routes))
    assert block is None
    assert set(run.failed) == {
        "treasury_10y",
        "treasury_2y",
        "dollar_broad",
        "gasoline_regular",
        "CUUR0000SA0",
        "CUSR0000SA0",
        "LNS14000000",
    }
    assert db.economy_observations() == {}


async def test_redirect_to_another_host_is_not_followed():
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if request.url.host == "www.eia.gov":
            return httpx.Response(302, headers={"location": "https://evil.example/feed.xml"})
        return httpx.Response(200, content=eia_rss())

    async with client_for(handler) as client:
        with pytest.raises(SourceError, match="evil.example"):
            await get_limited(client, src.EIA_GAS_URL, src.EIA_HOST)
    assert seen == ["www.eia.gov"]


async def test_redirect_on_the_same_host_is_followed_but_not_to_http():
    def handler(request):
        if request.url.path.endswith("old.xml"):
            return httpx.Response(
                301, headers={"location": "/petroleum/gasdiesel/includes/gas_diesel_rss.xml"}
            )
        if request.url.path.endswith("plain.xml"):
            return httpx.Response(301, headers={"location": "http://www.eia.gov/x.xml"})
        return httpx.Response(200, content=eia_rss())

    async with client_for(handler) as client:
        body = await get_limited(client, "https://www.eia.gov/old.xml", src.EIA_HOST)
        assert parse_eia_gasoline(body)
        with pytest.raises(SourceError, match="http"):
            await get_limited(client, "https://www.eia.gov/plain.xml", src.EIA_HOST)


async def test_lookalike_host_is_refused():
    async with client_for(lambda r: httpx.Response(200)) as client:
        with pytest.raises(SourceError):
            await get_limited(client, "https://www.eia.gov.evil.example/x", src.EIA_HOST)


async def test_three_megabyte_reply_is_refused_with_or_without_length():
    big = b"x" * (3 * 1024 * 1024)

    async def chunks():
        for i in range(0, len(big), 65536):
            yield big[i : i + 65536]

    def with_length(request):
        return httpx.Response(200, content=big)

    def streamed(request):
        return httpx.Response(200, content=chunks())

    for handler in (with_length, streamed):
        async with client_for(handler) as client:
            with pytest.raises(SourceError, match="bytes"):
                await get_limited(client, src.FED_H10_URL, src.FED_HOST)


async def test_http_error_status_and_timeout_are_failures(db):
    def handler(request):
        if request.url.host == "www.federalreserve.gov":
            raise httpx.ReadTimeout("slow")
        return Router(live_like_routes(), fail={"treasury"})(request)

    run = er.EconomyRun()
    async with client_for(handler) as client:
        await er.run_economy(db, client, TODAY, run)
    assert {"treasury_10y", "treasury_2y", "dollar_broad"} <= set(run.failed)
    assert "gasoline_regular" not in run.failed


def test_request_settings():
    assert src.TIMEOUT_S == 20.0 and src.MAX_BYTES == 2 * 1024 * 1024


# === fetch, plausibility and early January =========================================


async def test_implausible_yield_drops_only_that_series(db):
    routes = live_like_routes()
    lines = routes["treasury"].splitlines()
    cells = lines[1].split(",")
    cells[12] = "501"  # the 10 Yr cell of the newest row
    lines[1] = ",".join(cells)
    routes["treasury"] = "\n".join(lines)
    block, run = await run_once(db, Router(routes))
    assert "treasury_10y" in run.failed
    stored = db.economy_observations()
    assert "treasury_10y" not in stored and "treasury_2y" in stored
    assert "ten_year" not in by_key(block["indicators"])
    assert "two_year" in by_key(block["indicators"])


def test_early_january_needs_the_previous_year():
    assert treasury_years(date(2027, 1, 5)) == [2027, 2026]
    assert treasury_years(date(2027, 2, 10)) == [2027, 2026]
    assert treasury_years(date(2027, 3, 1)) == [2027]


async def test_early_january_merges_both_years_for_the_month_change(db):
    today = date(2027, 1, 6)
    days = business_days(today, 50)

    def handler(request):
        year = int(request.url.path.split("/")[-2])
        rows_ = {
            d: ("4.50", "5.00" if d < date(2027, 1, 1) else "5.20") for d in days if d.year == year
        }
        return httpx.Response(200, text=treasury_csv(rows_))

    async with client_for(handler) as client:
        result = await src.fetch_treasury(client, [CFG.series["treasury_10y"]], today)
    assert not result.failed
    db.upsert_economy_observations(result.observations, today.isoformat())
    ten = by_key(build_indicators(db.economy_observations(), CFG, today))["ten_year"]
    assert ten["month_change"] == 0.2 and ten["direction"] == "up"


# === store ==========================================================================


def test_existing_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.sqlite"
    first = Database(path)
    first.connect()
    first.conn.execute("DROP TABLE economy_observations")
    first.insert_market_data("BTC", "crypto_price", 1.0)
    first.close()
    with sqlite3.connect(path) as raw:
        names = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "economy_observations" not in names
    again = Database(path)
    again.connect()
    assert again.economy_observations() == {}
    assert (
        again.upsert_economy_observations({"treasury_10y": [("2026-12-08", 5.01)]}, "2026-12-08")
        == 1
    )
    assert len(again.get_latest_market_data()) == 1  # existing rows kept
    again.close()


def test_retention_keeps_400_days(db):
    db.upsert_economy_observations(
        {"treasury_10y": [("2025-11-02", 4.0), ("2025-11-03", 4.1), ("2026-12-08", 5.0)]},
        "2026-12-08",
    )
    assert db.prune_economy_observations("2026-12-08", 400) == 1
    assert [r["date"] for r in db.economy_observations()["treasury_10y"]] == [
        "2025-11-03",
        "2026-12-08",
    ]


def test_revision_updates_value_and_keeps_first_seen(db):
    db.upsert_economy_observations({"LNS14000000": [("2026-10-01", 4.1)]}, "2026-11-07")
    assert db.upsert_economy_observations({"LNS14000000": [("2026-10-01", 4.2)]}, "2026-12-05") == 0
    (row,) = db.economy_observations()["LNS14000000"]
    assert row["value"] == 4.2 and row["first_seen"] == "2026-11-07"


async def test_gasoline_history_builds_up_from_the_store(db):
    router = Router(live_like_routes())
    for weeks_ago in range(5, -1, -1):
        day = TODAY - timedelta(weeks=weeks_ago)
        router.routes["eia"] = eia_rss(
            day - timedelta(days=1), us=f"{3.30 + 0.03 * (5 - weeks_ago):.3f}"
        )
        await run_once(db, router, today=day)
    gas = db.economy_observations()["gasoline_regular"]
    assert len(gas) == 6
    ind = by_key(build_indicators(db.economy_observations(), CFG, TODAY))["gasoline"]
    assert ind["week_change"] == 0.9 and ind["month_change"] is not None
    assert ind["sparkline"] is not None


async def test_stale_stored_value_is_shown_until_its_limit(db):
    # Stored yesterday; today every source fails: the stored values are shown.
    await run_once(db, Router(live_like_routes()), today=TODAY - timedelta(days=1))
    failing = Router(live_like_routes(), fail={"treasury", "fed", "eia"})
    block, run = await run_once(db, failing)
    assert "treasury_10y" in run.failed
    assert "ten_year" in by_key(block["indicators"])
    # Eleven days later the daily series are past their 10-day limit.
    later = build_glance(db.economy_observations(), CFG, TODAY + timedelta(days=11))
    keys = set(by_key(later["indicators"])) if later else set()
    assert not keys & {"ten_year", "two_year", "dollar"}


def test_staleness_limits_per_frequency():
    stored = stored_all(
        treasury_10y=rows(daily_points(TODAY - timedelta(days=10), 5.0, 5.0)),
        treasury_2y=rows(daily_points(TODAY - timedelta(days=11), 4.8, 4.8)),
        gasoline_regular=rows(weekly_points(TODAY - timedelta(days=15), 3.4, 3.4)),
        # October ended 38 days ago: shown. September ended 69 days ago: left out.
        LNS14000000=monthly_rows(date(2026, 10, 1), 4.1, 4.1),
        cpi_12m=monthly_rows(date(2026, 9, 1), 3.7, 3.4),
    )
    keys = set(by_key(build_indicators(stored, CFG, TODAY)))
    assert "ten_year" in keys and "two_year" not in keys
    assert "gasoline" not in keys
    assert "unemployment" in keys and "inflation" not in keys


async def test_same_day_rerun_is_idempotent_and_calls_bls_once_per_series(db):
    router = Router(live_like_routes())
    first, run1 = await run_once(db, router)
    stored1 = db.economy_observations()
    second, run2 = await run_once(db, router)
    assert db.economy_observations() == stored1
    assert first == second
    assert router.hits("api.bls.gov") == 3
    bls_paths = [u.path for u in router.requests if u.host == "api.bls.gov"]
    assert len(bls_paths) == len(set(bls_paths)) == 3
    assert router.hits("home.treasury.gov") == 2  # the free sources are fetched again
    assert run2.failed == [] and run2.shown == run1.shown


async def test_bls_is_called_again_the_next_day(db):
    router = Router(live_like_routes())
    await run_once(db, router)
    await run_once(db, router, today=TODAY + timedelta(days=1))
    assert router.hits("api.bls.gov") == 6


async def test_a_failed_bls_call_still_counts_for_the_day(db):
    router = Router(live_like_routes(), fail={"LNS14000000"})
    _, run = await run_once(db, router)
    assert "LNS14000000" in run.failed
    router.fail.clear()
    await run_once(db, router)
    assert router.hits("api.bls.gov") == 3


async def test_full_run_shows_every_indicator(db):
    block, run = await run_once(db, Router(live_like_routes()))
    assert run.metadata() == {
        "shown": ["ten_year", "two_year", "dollar", "gasoline", "inflation", "unemployment"],
        "failed": [],
    }
    for item in block["indicators"]:
        assert item["date"] and item["date_label"]
    infl = by_key(block["indicators"])["inflation"]
    assert infl["value"] == round((1.0025**12 - 1) * 100, 1)
    assert "sa_month_change" in infl


# === glance rules ===================================================================


def test_points_for_yields_and_percent_for_dollar_and_gasoline():
    stored = stored_all(
        treasury_10y=rows(daily_points(TODAY, 5.01, 4.89)),
        dollar_broad=rows(daily_points(TODAY - timedelta(days=4), 123.0, 120.0)),
        gasoline_regular=rows(weekly_points(TODAY - timedelta(days=1), 3.5, 3.4)),
    )
    ind = by_key(build_indicators(stored, CFG, TODAY))
    assert ind["ten_year"]["month_change"] == 0.12
    assert ind["ten_year"]["month_label"] == "+0.12 pts"
    assert "%" not in ind["ten_year"]["month_label"]
    assert ind["dollar"]["month_change"] == 2.5 and ind["dollar"]["month_label"] == "+2.5%"
    assert ind["gasoline"]["week_label"] == "+2.9%"
    assert ind["gasoline"]["value_label"] == "$3.50"
    assert "0.12 points" in sentence(ind["ten_year"])
    assert "2.5%" in sentence(ind["dollar"])


def test_holiday_week_uses_the_nearest_day_within_four():
    latest = date(2026, 12, 1)
    points = [(date(2026, 11, 20), 4.0), (date(2026, 11, 25), 4.5), (latest, 5.0)]
    # 7 days before Dec 1 is Nov 24 (holiday, missing): Nov 25 is one day away.
    assert gl.nearest(points[:-1], latest - timedelta(days=7)) == (date(2026, 11, 25), 4.5)


def test_five_missing_observations_leave_no_change_figure():
    days = sorted(business_days(TODAY, 45))
    target = TODAY - timedelta(days=7)
    gap = {d for d in days if abs((d - target).days) <= 4}
    assert len(gap) >= 5
    points = [(d, 4.9) for d in days[:-1] if d not in gap] + [(days[-1], 5.0)]
    ind = by_key(build_indicators(stored_all(treasury_10y=rows(points)), CFG, TODAY))["ten_year"]
    assert ind["week_change"] is None and ind["week_label"] == "—"
    assert ind["month_change"] == 0.1


def test_nearest_ties_go_to_the_earlier_day():
    target = date(2026, 11, 10)
    points = [(date(2026, 11, 8), 1.0), (date(2026, 11, 12), 2.0)]
    assert gl.nearest(points, target) == (date(2026, 11, 8), 1.0)


@pytest.mark.parametrize(
    "change,band,expected",
    [
        (0.04, 0.05, "flat"),
        (-0.04, 0.05, "flat"),
        (0.05, 0.05, "up"),
        (-0.06, 0.05, "down"),
        (round(4.1 - 4.0, 1), 0.1, "up"),
        (0.0, 0.5, "flat"),
        (None, 0.5, None),
    ],
)
def test_flat_band(change, band, expected):
    assert gl.direction(change, band) == expected


def test_flat_band_comes_from_config():
    stored = stored_all(dollar_broad=rows(daily_points(TODAY - timedelta(days=4), 120.5, 120.0)))
    ind = by_key(build_indicators(stored, CFG, TODAY))["dollar"]
    assert CFG.indicators["dollar"]["flat_band"] == 0.5
    assert ind["month_change"] == 0.4 and ind["direction"] == "flat"


def test_monthly_level_previous_and_new_for_three_days():
    stored = stored_all(LNS14000000=monthly_rows(date(2026, 11, 1), 4.0, 4.1, new_today=True))
    for days_later, new in ((0, True), (2, True), (3, False)):
        ind = by_key(build_indicators(stored, CFG, TODAY + timedelta(days=days_later)))[
            "unemployment"
        ]
        assert ind["is_new"] is new
        assert ind["value_label"] == "4.0%" and ind["previous"]["label"] == "4.1%"
        assert ind["date_label"] == "November 2026" and ind["direction"] == "down"
        assert ind["change_label"] == "-0.1 pts"


def test_first_load_is_not_new():
    stored = stored_all(
        LNS14000000=[
            {**r, "first_seen": TODAY.isoformat()}
            for r in monthly_rows(date(2026, 11, 1), 4.0, 4.1)
        ]
    )
    assert by_key(build_indicators(stored, CFG, TODAY))["unemployment"]["is_new"] is False


def test_indicator_with_no_valid_data_is_left_out_and_block_hidden_with_one():
    one = {"treasury_10y": rows(daily_points(TODAY, 5.0, 4.9))}
    assert build_glance(one, CFG, TODAY) is None
    two = {**one, "treasury_2y": rows(daily_points(TODAY, 4.8, 4.8))}
    block = build_glance(two, CFG, TODAY)
    assert [i["key"] for i in block["indicators"]] == ["ten_year", "two_year"]
    assert build_glance({}, CFG, TODAY) is None


# === sparklines =====================================================================


def test_sparkline_needs_five_points():
    assert gl.sparkline([1, 2, 3, 4], "x") is None
    spark = gl.sparkline([1, 2, 3, 4, 5], "x")
    assert spark and len(spark["points"].split()) == 5


def test_sparkline_lengths_per_frequency():
    stored = stored_all(
        treasury_10y=rows(daily_points(TODAY, 5.0, 4.9, back=90)),
        gasoline_regular=rows(weekly_points(TODAY - timedelta(days=1), 3.5, 3.4, n=30)),
        LNS14000000=monthly_rows(date(2026, 11, 1), 4.0, 4.1),
    )
    ind = by_key(build_indicators(stored, CFG, TODAY))
    ten = ind["ten_year"]["sparkline"]
    assert len(ten["points"].split()) == len(business_days(TODAY, 30))
    assert "last 30 days" in ten["label"]
    assert len(ind["gasoline"]["sparkline"]["points"].split()) == 12
    assert len(ind["unemployment"]["sparkline"]["points"].split()) == 12


def test_gasoline_with_four_weeks_has_no_sparkline():
    stored = stored_all(
        gasoline_regular=rows(weekly_points(TODAY - timedelta(days=1), 3.5, 3.4, n=4))
    )
    assert by_key(build_indicators(stored, CFG, TODAY))["gasoline"]["sparkline"] is None


# === the read =======================================================================

UP_WORDS = ("rose", "up", "strengthened", "more expensive", "higher")
DOWN_WORDS = ("fell", "down", "weakened", "cheaper", "lower")
FLAT_WORDS = ("little changed", "held")
ADVICE = ("should", "buy", "sell", "consider", "will ", "expect", "because", "due to", "forecast")


def has(text: str, words) -> bool:
    return any(re.search(rf"\b{re.escape(w.strip())}\b", text, re.IGNORECASE) for w in words)


def stored_with_move(key: str, sign: int) -> dict[str, list[dict]]:
    """Fresh data where indicator *key* moves by *sign* (-1, 0, +1) well past its band."""
    if key == "ten_year":
        return stored_all(treasury_10y=rows(daily_points(TODAY, 5.0 + 0.2 * sign, 5.0)))
    if key == "two_year":
        return stored_all(treasury_2y=rows(daily_points(TODAY, 4.8 + 0.2 * sign, 4.8)))
    if key == "dollar":
        return stored_all(
            dollar_broad=rows(daily_points(TODAY - timedelta(days=4), 120 + 3 * sign, 120))
        )
    if key == "gasoline":
        return stored_all(
            gasoline_regular=rows(weekly_points(TODAY - timedelta(days=1), 3.4 + 0.2 * sign, 3.4))
        )
    if key == "inflation":
        return stored_all(
            cpi_12m=monthly_rows(date(2026, 11, 1), 2.9 + 0.3 * sign, 2.9, new_today=True)
        )
    return stored_all(
        LNS14000000=monthly_rows(date(2026, 11, 1), 4.0 + 0.2 * sign, 4.0, new_today=True)
    )


@pytest.mark.parametrize("key", list(CFG.indicators))
@pytest.mark.parametrize("sign", [1, -1, 0])
def test_every_template_sentence_agrees_with_its_sign(key, sign):
    item = by_key(build_indicators(stored_with_move(key, sign), CFG, TODAY))[key]
    expected = {1: "up", -1: "down", 0: "flat"}[sign]
    assert item["direction"] == expected
    text = sentence(item)
    words = {"up": UP_WORDS, "down": DOWN_WORDS, "flat": FLAT_WORDS}
    assert has(text, words[expected]), text
    for other, ws in words.items():
        if other != expected:
            assert not has(text, ws), text
    assert not has(text, ADVICE), text
    if item["change_unit"] == "points" and item["frequency"] != "monthly":
        assert "%" not in text.split(",", 1)[1].replace(item["value_label"], ""), text
    # The whole read agrees as well: every direction word matches a computed sign.
    for line in build_read(build_indicators(stored_with_move(key, sign), CFG, TODAY)):
        assert not has(line, ADVICE), line


@pytest.mark.parametrize("key", list(CFG.indicators))
def test_sentence_without_a_change_has_no_direction_word(key):
    item = by_key(build_indicators(stored_all(), CFG, TODAY))[key]
    item = {**item, "direction": None, "change": None, "previous": None}
    text = sentence(item)
    assert not has(text, UP_WORDS + DOWN_WORDS + FLAT_WORDS), text
    assert item["value_label"] in text


def test_read_leads_with_a_new_release_then_the_largest_move():
    stored = stored_all(
        LNS14000000=monthly_rows(date(2026, 11, 1), 4.2, 4.0, new_today=True),
        treasury_10y=rows(daily_points(TODAY, 5.10, 5.0)),  # 2 bands
        dollar_broad=rows(daily_points(TODAY - timedelta(days=4), 126.0, 120.0)),  # 10 bands
    )
    read = build_glance(stored, CFG, TODAY)["read"]
    assert 2 <= len(read) <= 3
    assert read[0].startswith("New jobs figures: the unemployment rate rose to 4.2% in November")
    assert read[1].startswith("The dollar strengthened")
    assert read[2].startswith("Borrowing costs rose")


def test_ten_year_move_carries_the_mortgage_meaning():
    stored = stored_all(treasury_10y=rows(daily_points(TODAY, 5.01, 4.89)))
    read = build_glance(stored, CFG, TODAY)["read"]
    assert (
        read[0]
        == "Borrowing costs rose: the 10-year Treasury yields 5.01%, up 0.12 points in a month."
    )
    assert read[1] == "A higher Treasury yield tends to push mortgage rates up."
    down = build_glance(stored_all(treasury_10y=rows(daily_points(TODAY, 4.77, 4.89))), CFG, TODAY)
    assert down["read"][1] == "A lower Treasury yield tends to pull mortgage rates down."


def test_quiet_week_says_so():
    quiet = stored_all(treasury_10y=rows(daily_points(TODAY, 5.0, 5.0)))
    read = build_glance(quiet, CFG, TODAY)["read"]
    assert read == [
        gl.QUIET,
        "The 10-year Treasury yield held near 5.00%, little changed over the past month.",
    ]
    # A month-long move with a still week: quiet week first, then the move.
    month_only = stored_all(
        treasury_10y=rows(
            [(d, 4.8) for d, _ in daily_points(TODAY, 0, 0)[:-12]]
            + [(d, 5.0) for d, _ in daily_points(TODAY, 0, 0)[-12:]]
        )
    )
    read = build_glance(month_only, CFG, TODAY)["read"]
    assert read[0] == gl.QUIET and read[1].startswith("Borrowing costs rose")


def test_read_is_two_or_three_sentences_in_every_combination():
    for key in CFG.indicators:
        for sign in (1, -1, 0):
            read = build_glance(stored_with_move(key, sign), CFG, TODAY)["read"]
            assert 2 <= len(read) <= 3, (key, sign, read)


def test_no_model_is_called(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network or model call")

    monkeypatch.setattr(httpx.AsyncClient, "send", boom)
    monkeypatch.setattr(httpx.Client, "send", boom)
    assert build_glance(stored_all(), CFG, TODAY)


# === render =========================================================================


def _html(block, market=None) -> str:
    from src.publishers.html import render_dashboard

    return render_dashboard(
        articles=[
            {
                "category": "World News",
                "title": "T",
                "source": "S",
                "url": "https://e.x",
                "summary": "s",
            }
        ],
        market_data=market or [],
        health_checks=[],
        economy=block,
        section_titles={},
        template_dir=Path("templates"),
    )


def test_page_block_replaces_markets_with_arrow_word_and_sources():
    stored = stored_all(
        treasury_10y=rows(daily_points(TODAY, 5.01, 4.89)),
        LNS14000000=monthly_rows(date(2026, 11, 1), 4.0, 4.1, new_today=True),
    )
    block = build_glance(stored, CFG, TODAY)
    html = _html(block)
    assert "<h2>Economy at a glance</h2>" in html and "Markets" not in html
    assert html.index("<h2>Economy at a glance</h2>") < html.index("<h3>World News</h3>")
    # The arrow is hidden from screen readers; the word says the same.
    for arrow, word in (("▲", "up"), ("▼", "down"), ("→", "flat")):
        assert f'<span aria-hidden="true">{arrow}</span> {word}</p>' in html
    for name in (
        "U.S. Department of the Treasury",
        "Federal Reserve",
        "Energy Information Administration",
        "Bureau of Labor Statistics",
    ):
        assert name in html
    section = html[html.index('id="economy"') : html.index("<h3>World News</h3>")]
    assert "<script" not in section and 'style="color' not in section
    spark = re.search(r'<svg class="sparkline"[^>]*role="img"[^>]*aria-label="([^"]*)"', section)
    assert spark and spark.group(1).startswith("10-year Treasury yield, last 30 days")
    assert ">new<" in html
    assert "1 week: " in html and "pts" in html
    assert "DeFi" not in html and "TVL" not in html


def test_page_hides_block_and_crypto_when_absent():
    html = _html(None)
    assert "<h2>Economy at a glance</h2>" not in html and "<h2>Crypto prices</h2>" not in html


def test_page_shows_small_crypto_list_when_data_exists():
    market = [{"symbol": "BTC", "value": 67432.5, "change_pct": 2.35, "data_type": "crypto_price"}]
    html = _html(None, market)
    assert "<h2>Crypto prices</h2>" in html and "$67,432" in html and "▲ up 2.4% in 24 h" in html


def test_terminal_block(capsys, monkeypatch):
    from src.publishers.terminal import render_terminal

    monkeypatch.setenv("COLUMNS", "400")
    block = build_glance(stored_all(treasury_10y=rows(daily_points(TODAY, 5.01, 4.89))), CFG, TODAY)
    render_terminal(articles=[], market_data=[], health_checks=[], economy=block, section_titles={})
    out = capsys.readouterr().out
    assert "Economy at a glance" in out and "▲ up" in out and "Bureau of Labor Statistics" in out
    assert "Markets" not in out


# === removal, config, pipeline ======================================================


def test_fred_finnhub_and_defi_are_gone():
    import src.fetchers.crypto as crypto
    from src.config import APIKeys

    assert not Path("src/fetchers/financial.py").exists()
    assert not hasattr(crypto, "fetch_defi_llama_tvl")
    assert not {"fred", "finnhub"} & set(APIKeys.__dataclass_fields__)


def test_old_market_rows_are_not_shown(db):
    db.insert_market_data("DEFI_TVL", "defi_tvl", 9e10)
    db.insert_market_data("DGS10", "fred_series", 4.2)
    db.insert_market_data("BTC", "crypto_price", 67000.0, 1.0)
    assert [r["symbol"] for r in db.get_latest_market_data()] == ["BTC"]


def test_economy_enabled_defaults_true(monkeypatch):
    from src.config import load_config

    monkeypatch.delenv("ECONOMY_ENABLED", raising=False)
    assert load_config().economy_enabled is True
    monkeypatch.setenv("ECONOMY_ENABLED", "false")
    assert load_config().economy_enabled is False


async def test_pipeline_step_disabled_or_failing_is_never_fatal(monkeypatch, db):
    import src.main as main
    from src.config import load_config

    monkeypatch.setenv("ECONOMY_ENABLED", "false")
    run = er.EconomyRun()
    assert await main._economy(load_config(), db, None, run) is None
    assert run.metadata() == {"shown": [], "failed": []}

    async def boom(*a, **k):
        raise RuntimeError("unexpected")

    monkeypatch.setenv("ECONOMY_ENABLED", "true")
    monkeypatch.setattr(main, "run_economy", boom)
    run = er.EconomyRun()
    assert await main._economy(load_config(), db, None, run) is None
    assert run.metadata()["failed"] == ["economy"]


async def test_unusable_config_skips_the_block(monkeypatch, db):
    def bad():
        raise ValueError("broken toml")

    monkeypatch.setattr(er, "load_economy_config", bad)
    block, run = await run_once(db, Router(live_like_routes()))
    assert block is None and run.failed == ["config"]


def test_config_rejects_unknown_series_and_units(tmp_path):
    text = Path(src.CONFIG_PATH).read_text(encoding="utf-8")
    bad = tmp_path / "e.toml"
    bad.write_text(text.replace('series = "treasury_2y"', 'series = "nope"'), encoding="utf-8")
    with pytest.raises(ValueError):
        load_economy_config(bad)
    bad.write_text(
        text.replace('change_unit = "percent"', 'change_unit = "bps"', 1), encoding="utf-8"
    )
    with pytest.raises(ValueError):
        load_economy_config(bad)


def test_full_pipeline_golden_unchanged_no_generate_calls_and_status(tmp_path, monkeypatch):
    """``cli run`` on the golden fixture with the economy sources served by a mock."""
    import tests.test_signals_golden as golden

    today = datetime.now(timezone.utc).date()
    router = Router(live_like_routes(today))

    async def economy_with_mock(db, client, day, run):
        async with client_for(router) as mock_client:
            return await er.run_economy(db, mock_client, day, run)

    monkeypatch.setattr(golden, "_no_economy", economy_with_mock)
    workdir = tmp_path / "run"
    artifact, stub = golden.run_pipeline_on(golden.load_fixture_articles(), workdir)
    expected = golden.strip_ignored(json.loads(golden.GOLDEN_PATH.read_text(encoding="utf-8")))
    assert golden.strip_ignored(artifact) == expected
    assert len(stub.generate_calls) == len(golden.load_fixture_articles())
    assert "Treasury" not in json.dumps(stub.generate_calls)

    status = json.loads((workdir / "data" / "last_run.json").read_text(encoding="utf-8"))
    assert status["status"] == "ok"
    assert status["economy"]["failed"] == []
    assert "ten_year" in status["economy"]["shown"]
    page = (workdir / "data" / "output" / "dashboard.html").read_text(encoding="utf-8")
    assert "Economy at a glance" in page and "Markets" not in page
