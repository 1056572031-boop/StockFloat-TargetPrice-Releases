"""行情展示状态控制器。

价格转换、动画和绘制回调仍在兼容层；本对象先拥有展示状态，避免网络线程状态
与渲染中间值继续混在 QWidget 字段里。
"""

from __future__ import annotations

from typing import Any

from sf_window_state import QuoteState


class QuotePresentationController:
    def __init__(self, state: QuoteState | None = None):
        self.state = state or QuoteState()

    def reset_for_stock(self) -> None:
        self.state.quote = None
        self.state.minute_points = []
        self.state.minute_day = ""
        self.state.minute_stale = False
        self.state.quote_stale = False
        self.state.quote_clock_skew_sec = 0.0
        self.state.real_price = 0.0
        self.state.price_is_fallback = False
        self.state.pct_unknown = False
        self.state.disp_price = None
        self.state.disp_pct = None
        self.state.line_ver += 1
        self.state.chart_changed = True
        self.state.need_redraw = True
        self.state.width_dirty = True

    def refresh_quote_staleness(self, now, is_current) -> bool:
        """Refresh display-only quote freshness without triggering business evaluation."""
        quote = self.state.quote
        stale = False
        skew = 0.0
        if quote is not None:
            try:
                skew = (quote.source_time - now).total_seconds()
            except (AttributeError, TypeError):
                skew = 0.0
            stale = not is_current(quote, now)
        changed = stale != self.state.quote_stale
        self.state.quote_stale = stale
        self.state.quote_clock_skew_sec = skew
        return changed

    def diagnostics(self) -> dict[str, Any]:
        return {
            "has_quote": self.state.quote is not None,
            "minute_points": len(self.state.minute_points),
            "minute_day": self.state.minute_day,
            "minute_retry_backoff_streak": self.state.minute_retry_backoff_streak,
            "price_is_fallback": self.state.price_is_fallback,
            "quote_stale": self.state.quote_stale,
            "quote_clock_skew_sec": self.state.quote_clock_skew_sec,
        }
