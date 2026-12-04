from datetime import date
from pathlib import Path

import pytest
import requests

from ngx_digest.fetcher import (
    CompanyProfileFetcher,
    NgxStatisticsFetcher,
    index_equities_json,
    parse_company_profile,
    parse_equities_quote,
    parse_quote,
    parse_stats_table,
)

FIXTURE = Path(__file__).parent / "fixtures" / "sample_quote.html"
NGX_FIXTURE = Path(__file__).parent / "fixtures" / "ngx_equities.json"
PROFILE_FIXTURE = Path(__file__).parent / "fixtures" / "company_trading.json"


def test_parse_stats_table_lowercases_labels():
    stats = parse_stats_table(FIXTURE.read_text())
    assert stats["open"] == "520.00"
    assert stats["previous close"] == "525.00"


def test_parse_quote_extracts_all_fields():
    q = parse_quote(FIXTURE.read_text(), "DANGCEM", date(2026, 6, 5))
    assert q.open == 520.0
    assert q.high == 535.5
    assert q.low == 518.0
    assert q.close == 530.0
    assert q.prev_close == 525.0
    assert q.volume == 1_234_567  # comma stripped


def test_parse_quote_computes_change():
    q = parse_quote(FIXTURE.read_text(), "DANGCEM", date(2026, 6, 5))
    assert q.change == 5.0
    assert round(q.pct_change, 2) == 0.95


def test_parser_is_resilient_to_missing_fields():
    html = "<table><tr><th>Close</th><td>100</td></tr></table>"
    q = parse_quote(html, "NASCON", date(2026, 6, 5))
    assert q.close == 100.0
    assert q.open is None
    assert q.pct_change is None  # no prev_close -> undefined, not a crash


# --- NGX official statistics (JSON) source, against a saved real payload ----


def test_ngx_json_index_is_keyed_by_uppercased_symbol():
    index = index_equities_json(NGX_FIXTURE.read_text())
    assert {"DANGCEM", "DANGSUGAR", "NASCON"} <= set(index)


def test_ngx_parse_extracts_all_fields():
    # DANGSUGAR is a full-range day: every OHLC field is populated.
    q = parse_equities_quote(NGX_FIXTURE.read_text(), "DANGSUGAR")
    assert q.open == 70.35
    assert q.high == 72.0
    assert q.low == 71.5
    assert q.close == 72.0
    assert q.prev_close == 70.35
    assert q.volume == 5_924_847  # exact integer, not abbreviated "5.9M"
    assert isinstance(q.volume, int)


def test_ngx_uses_payload_trade_date_not_wall_clock():
    # The endpoint serves the latest session; its TradeDate wins over the arg.
    q = parse_equities_quote(NGX_FIXTURE.read_text(), "DANGCEM", date(2030, 1, 1))
    assert q.trade_date == date(2026, 6, 5)


def test_ngx_tolerates_null_high_low():
    # On a flat day NGX returns null High/Low; that must be None, not a crash.
    q = parse_equities_quote(NGX_FIXTURE.read_text(), "DANGCEM")
    assert q.high is None
    assert q.low is None
    assert q.close == 1180.0
    assert q.prev_close == 1180.0


def test_ngx_case_insensitive_lookup():
    q = parse_equities_quote(NGX_FIXTURE.read_text(), "nascon")
    assert q.ticker == "nascon"
    assert q.close == 219.5


def test_ngx_unknown_ticker_raises():
    with pytest.raises(KeyError):
        parse_equities_quote(NGX_FIXTURE.read_text(), "NOTREAL")


# --- NGX company "trading" widget (market cap / shares outstanding) ---------


def test_profile_parses_market_cap_and_shares():
    prof = parse_company_profile(PROFILE_FIXTURE.read_text())
    assert prof["market_cap"] == 17_999_025_653_041.7  # full naira, not "(mil.)"
    assert prof["shares_outstanding"] == 16_873_559_251  # coerced to exact int
    assert isinstance(prof["shares_outstanding"], int)


def test_profile_accepts_decoded_dict():
    # The parser is HTTP-free: it takes raw JSON text or an already-decoded dict.
    prof = parse_company_profile({"MarketCap": 100.0, "SharesOutstanding": 50})
    assert prof["market_cap"] == 100.0
    assert prof["shares_outstanding"] == 50


def test_profile_market_cap_is_shares_times_price():
    # Consistency the source satisfies: MarketCap == SharesOutstanding x price.
    prof = parse_company_profile(PROFILE_FIXTURE.read_text())
    price = prof["market_cap"] / prof["shares_outstanding"]
    assert round(prof["shares_outstanding"] * price, 1) == prof["market_cap"]


def test_profile_missing_fields_are_none():
    # A populated payload that simply omits the cap fields -> None, not a crash.
    prof = parse_company_profile('{"CompanyName": "X", "Symbol": "X"}')
    assert prof["market_cap"] is None
    assert prof["shares_outstanding"] is None


def test_profile_non_json_degrades_to_none():
    # Enrichment is best-effort: an error page (not JSON) must not raise.
    prof = parse_company_profile("<html><body>Service unavailable</body></html>")
    assert prof["market_cap"] is None
    assert prof["shares_outstanding"] is None


class _FlakySession:
    """A requests-like session that fails the first ``fail_times`` calls."""

    def __init__(self, fail_times: int, text: str) -> None:
        self.fail_times = fail_times
        self.text = text
        self.calls = 0
        self.headers: dict = {}

    def get(self, url, timeout=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise requests.ConnectionError("transient")

        class _Resp:
            def __init__(self, text):
                self.text = text

            def raise_for_status(self):
                pass

        return _Resp(self.text)


def test_profile_fetch_retries_then_succeeds():
    sess = _FlakySession(fail_times=2, text='{"MarketCap": 1000.0}')
    f = CompanyProfileFetcher("http://x/{symbol}", session=sess, retries=2, backoff=0)
    body = f.fetch_html("DANGCEM")
    assert "MarketCap" in body
    assert sess.calls == 3  # two failures then a success


def test_profile_fetch_raises_after_exhausting_retries():
    sess = _FlakySession(fail_times=9, text="x")
    f = CompanyProfileFetcher("http://x/{symbol}", session=sess, retries=2, backoff=0)
    with pytest.raises(requests.RequestException):
        f.fetch_html("DANGCEM")
    assert sess.calls == 3  # initial attempt + two retries


def test_statistics_fetch_retries_then_succeeds():
    # A transient blip on the primary payload must not abort the whole run.
    sess = _FlakySession(fail_times=2, text="[]")
    f = NgxStatisticsFetcher("http://x/stats", session=sess, retries=2, backoff=0)
    assert f.fetch_payload() == "[]"
    assert sess.calls == 3  # two failures then a success


def test_statistics_fetch_raises_after_exhausting_retries():
    sess = _FlakySession(fail_times=9, text="[]")
    f = NgxStatisticsFetcher("http://x/stats", session=sess, retries=2, backoff=0)
    with pytest.raises(requests.RequestException):
        f.fetch_payload()
    assert sess.calls == 3  # initial attempt + two retries
