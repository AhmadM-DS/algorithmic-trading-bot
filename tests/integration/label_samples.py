"""
label_samples.py
Shared rows for the label tests: signals with their features and sizes, and live positions with their result
"""

#Standard Library
from datetime import datetime, timedelta, timezone
from decimal import Decimal

#Local Imports
from ml import FEATURE_VERSION
from risk_samples import add_strategy, ticker_id
from storage.fills import close_position, insert_position
from storage.risk import insert_risk_decision
from storage.signals import insert_signal, insert_signal_features

GENERATED_AT = datetime(2026, 12, 1, 15, 15, 7, tzinfo=timezone.utc)
"""10:15:07 New York on a Tuesday"""

def add_signal(conn, strategy_id: int, *, side: str = "buy", skip_reasons: tuple = (), ticker: str = "AAPL",
               holding_type: str = "day", generated_at: datetime = GENERATED_AT, stop_price: float | None = 98.0,
               target_price: float | None = 104.0, features: dict | None = None,
               feature_version: str | None = FEATURE_VERSION) -> int:
    """Save a signal (a taken buy unless told otherwise) with its features and return its signal_id"""
    if side == "sell":
        stop_price = target_price = None
    signal_id = insert_signal(
        conn, side=side, time_frame="15Min", holding_type=holding_type, ticker=ticker, strategy_id=strategy_id,
        quantity=0 if skip_reasons else 5, stop_price=stop_price, target_price=target_price, reason="test",
        strategy_version="1.0.0", generated_at=generated_at, source="live", git_commit="a" * 40,
        market_data_plan="delayed", data_feed="sip", skip_reasons=skip_reasons, feature_version=feature_version)
    insert_signal_features(conn, signal_id, features or {})
    return signal_id

def add_shadow_buy(conn, strategy_id: int, *, sized: int | None = 3, **changes) -> int:
    """Save a shadow buy and, unless sized is None, the risk decision that sized it"""
    signal_id = add_signal(conn, strategy_id, skip_reasons=("shadow",), **changes)
    if sized is not None:
        insert_risk_decision(conn, signal_id, sizer="fixed_fraction:1.0.0", sized_quantity=sized, equity=1000,
                             buying_power=1000, trading_budget=250, account_exposure=0, strategy_exposure=0,
                             ticker_exposure=0, open_positions=0, shares_held=0, broker_shares=0,
                             strategy_daily_pnl=0, strategy_drawdown=0, account_daily_change=0, start_equity=1000)
    return signal_id

def add_position(conn, strategy_id: int, signal_id: int, *, realized_pnl: str | None, ticker: str = "AAPL") -> int:
    """Open the live position a buy filled, and close it with realized_pnl unless that's None"""
    position_id = insert_position(conn, strategy_id=strategy_id, ticker_id=ticker_id(conn, ticker),
                                  signal_id=signal_id, time_frame="15Min", holding_type="day",
                                  opened_at=GENERATED_AT + timedelta(seconds=2), quantity=5, price=Decimal("100"))
    if realized_pnl is not None:
        close_position(conn, position_id, GENERATED_AT + timedelta(hours=1), "take_profit", Decimal(realized_pnl))
    return position_id

def set_label(conn, signal_id: int, label_pnl: str, label_version: str = "1.0.0"):
    """Write a simulated label the way the labeler does"""
    conn.execute("UPDATE signals SET label_pnl = ?, label_source = 'simulated', label_version = ? "
                 "WHERE signal_id = ?", (Decimal(label_pnl), label_version, signal_id))
