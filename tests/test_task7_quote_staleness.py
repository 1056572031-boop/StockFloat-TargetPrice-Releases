# -*- coding: utf-8 -*-
"""F13-F16 行情新鲜度、竞价分时和分时退避的行为锁。"""

from datetime import datetime, timedelta, timezone
from unittest import mock

from sf_quote import QuoteData, quote_is_current
from sf_quote_loop import intraday_minute_retry_interval
from sf_quote_presentation import QuotePresentationController
from sf_window_state import QuoteState
import sf_quote
import stock_float_window as window
from tests._base import SFCase


_TZ = timezone(timedelta(hours=8))


def _wire(host, **members):
    for key, value in members.items():
        setattr(host, key, value)
    return host


def _peek(host, name):
    return getattr(host, name)


class TestQuoteFreshnessRules(SFCase):
    def _quote(self, stamp):
        return QuoteData({"code": "sh600519", "price": "101"},
                         stamp.strftime("%Y%m%d%H%M%S"), source_code="sh600519")

    def _presentation(self, quote):
        return QuotePresentationController(QuoteState(quote=quote))

    def test_a_share_source_one_second_ahead_is_current(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        quote = self._quote(now + timedelta(seconds=1))
        self.assertTrue(quote_is_current(quote, now))

    def test_a_share_source_six_seconds_ahead_is_stale(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        quote = self._quote(now + timedelta(seconds=6))
        self.assertFalse(quote_is_current(quote, now))

    def test_us_source_one_second_ahead_remains_stale(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        quote = self._quote(now + timedelta(seconds=1))
        quote.source_code = "usAAPL"
        self.assertFalse(quote_is_current(quote, now))

    def test_displayed_intraday_quote_becomes_stale_without_re_evaluation(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        presentation = self._presentation(self._quote(now - timedelta(seconds=121)))
        self.assertTrue(presentation.refresh_quote_staleness(now, quote_is_current))
        self.assertTrue(presentation.state.quote_stale)

    def test_hong_kong_expired_quote_becomes_stale_without_re_evaluation(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        quote = self._quote(now - timedelta(seconds=121))
        quote.source_code = "hk00700"
        presentation = self._presentation(quote)
        self.assertTrue(presentation.refresh_quote_staleness(now, quote_is_current))
        self.assertTrue(presentation.state.quote_stale)

    def test_us_same_day_quote_stays_visible_outside_regular_session(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        quote = self._quote(now - timedelta(seconds=121))
        quote.source_code = "usAAPL"
        presentation = self._presentation(quote)
        self.assertFalse(presentation.refresh_quote_staleness(now, quote_is_current))
        self.assertFalse(presentation.state.quote_stale)

    def test_us_quote_expires_during_new_york_regular_session(self):
        now = datetime(2026, 10, 15, 22, 0, tzinfo=_TZ)
        quote = self._quote(now - timedelta(seconds=121))
        quote.source_code = "usAAPL"
        self.assertFalse(quote_is_current(quote, now))

    def test_us_quote_keeps_same_day_price_outside_regular_session(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        quote = self._quote(now - timedelta(seconds=121))
        quote.source_code = "usAAPL"
        self.assertTrue(quote_is_current(quote, now))

    def test_us_quote_keeps_same_day_price_over_new_york_weekend(self):
        now = datetime(2026, 10, 18, 22, 0, tzinfo=_TZ)
        quote = self._quote(now - timedelta(seconds=121))
        quote.source_code = "usAAPL"
        self.assertTrue(quote_is_current(quote, now))

    def test_quote_refresh_records_clock_skew_without_target_evaluation(self):
        now = datetime(2026, 10, 15, 10, 0, tzinfo=_TZ)
        presentation = self._presentation(self._quote(now + timedelta(seconds=1)))
        self.assertFalse(presentation.refresh_quote_staleness(now, quote_is_current))
        self.assertFalse(presentation.state.quote_stale)
        self.assertEqual(presentation.diagnostics()["quote_clock_skew_sec"], 1.0)

    def test_preopen_previous_close_is_not_marked_stale(self):
        preopen = datetime(2026, 10, 15, 9, 20, tzinfo=_TZ)
        presentation = self._presentation(self._quote(datetime(2026, 10, 14, 15, 0, tzinfo=_TZ)))
        self.assertFalse(presentation.refresh_quote_staleness(preopen, quote_is_current))
        self.assertFalse(presentation.state.quote_stale)

    def test_monday_preopen_skips_weekend_to_friday_close(self):
        monday = datetime(2026, 10, 19, 9, 20, tzinfo=_TZ)
        friday_close = self._quote(datetime(2026, 10, 16, 15, 0, tzinfo=_TZ))
        self.assertTrue(quote_is_current(friday_close, monday))

    def test_presentation_diagnostics_exposes_quote_clock_skew(self):
        diagnostics = QuotePresentationController(QuoteState(quote_clock_skew_sec=1.0)).diagnostics()
        self.assertEqual(diagnostics["quote_clock_skew_sec"], 1.0)


class TestIntradayMinuteBackoff(SFCase):
    def test_failures_back_off_as_2_4_8_16_then_cap_at_30(self):
        self.assertEqual(
            [intraday_minute_retry_interval(streak) for streak in range(1, 8)],
            [2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0],
        )

    def test_non_positive_or_invalid_failure_streak_is_not_a_retry(self):
        for value in (0, -1, None, "bad"):
            with self.subTest(value=value):
                self.assertEqual(intraday_minute_retry_interval(value), 0.0)


class TestPreOpenMinuteRules(SFCase):
    def test_preopen_empty_primary_does_not_call_fallback(self):
        now = datetime(2026, 10, 15, 9, 20, tzinfo=_TZ)
        with mock.patch.object(sf_quote, "_beijing_now", return_value=now), \
                mock.patch.object(sf_quote, "_fetch_minute_primary", return_value=[]), \
                mock.patch.object(sf_quote, "fetch_minute_fallback") as fallback:
            self.assertEqual(sf_quote.fetch_minute("sh600519"), [])
        fallback.assert_not_called()

    def test_preopen_non_a_share_empty_primary_uses_fallback(self):
        now = datetime(2026, 10, 15, 9, 20, tzinfo=_TZ)
        fallback_points = [("0920", 101.0, 100.0)]
        for code in ("hk00700", "usAAPL"):
            with self.subTest(code=code), \
                    mock.patch.object(sf_quote, "_beijing_now", return_value=now), \
                    mock.patch.object(sf_quote, "_fetch_minute_primary", return_value=[]), \
                    mock.patch.object(sf_quote, "fetch_minute_fallback", return_value=fallback_points) as fallback:
                self.assertEqual(sf_quote.fetch_minute(code), fallback_points)
            fallback.assert_called_once_with(code)

    def test_preopen_waiting_is_false_on_weekend(self):
        weekend = datetime(2026, 10, 17, 9, 20, tzinfo=_TZ)
        self.assertFalse(sf_quote.minute_auction_waiting(weekend))

    def test_a_share_preopen_waiting_uses_the_default_clock_on_weekend(self):
        weekend = datetime(2026, 10, 17, 9, 20, tzinfo=_TZ)
        with mock.patch.object(sf_quote, "_beijing_now", return_value=weekend):
            self.assertFalse(sf_quote.minute_auction_waiting(code="sh600519"))
