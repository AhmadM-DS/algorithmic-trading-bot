"""
signals.py
Save every buy or sell signal, taken or skipped, with the reasons it was skipped
"""

#Standard Library
from datetime import datetime

#Third Party Libraries
import pandas as pd

#Local Imports
from data import NEW_YORK
from logger import db_log
from storage.connections import to_db_time
from storage.watchlist import get_or_create_ticker

FEATURES_PER_INSERT = 500
"""Three parameters a row, under SQL Server's 2100 a statement"""

def _skip_reason_ids(conn, codes: tuple) -> list:
    """Return the skip_reason_id of each code, in the same order"""
    if not codes:
        return []
    marks = ", ".join("?" * len(codes))
    rows = conn.cursor().execute(f"SELECT code, skip_reason_id FROM skip_reasons WHERE code IN ({marks})",
                                 codes).fetchall()
    ids = {row.code: row.skip_reason_id for row in rows}
    for code in codes:
        if code not in ids:
            raise ValueError(f"Unknown skip code {code!r}. Expected a code in the skip_reasons table")
    return [ids[code] for code in codes]

def insert_signal(conn, *, side: str, time_frame: str, holding_type: str, ticker: str, strategy_id: int,
                  quantity: int, stop_price: float | None, target_price: float | None, reason: str,
                  strategy_version: str, generated_at: datetime, source: str, git_commit: str,
                  market_data_plan: str, data_feed: str, skip_reasons: tuple,
                  feature_version: str | None = None, model_version: str | None = None,
                  probability: float | None = None) -> int:
    """Save one signal; it's taken when it has no skip reasons

    The ticker is found or created (first_seen = the New York date of generated_at). The model and label columns
    stay empty until the labeler fills them. Doesn't commit.

    Parameters:
        conn (Connection): An open database connection
        side (str): "buy" or "sell"
        time_frame (str): The strategy's time frame, e.g. "15Min"
        holding_type (str): "day" or "swing"
        ticker (str): The stock symbol
        strategy_id (int): The strategy that decided it
        quantity (int): Shares approved; 0 when skipped
        stop_price (float | None): The buy's stop; None on sells
        target_price (float | None): The buy's target; None on sells
        reason (str): Why the strategy fired
        strategy_version (str): The strategy's VERSION
        generated_at (datetime): The cycle's time, timezone-aware
        source (str): "live" or "backtest"
        git_commit (str): The running code's commit
        market_data_plan (str): MARKET_DATA_PLAN
        data_feed (str): The candle feed, e.g. "sip"
        skip_reasons (tuple): Skip codes, most important first; empty when taken
        feature_version (str | None): The feature builder's FEATURE_VERSION; None when it never ran
        model_version (str | None): The entry model's "name version" on a buy; None on a sell (never scored) or
            when the entry model failed
        probability (float | None): The model's probability of a win, 0 to 1; None when it gave none

    Returns:
        The new signal_id as an int

    Raises:
        ValueError, before anything is saved, for an unknown skip code or a quantity that contradicts the skip
        reasons (above 0 with reasons, 0 without)
    """
    if (quantity > 0) == bool(skip_reasons):
        state = "with" if skip_reasons else "with no"
        raise ValueError(f"quantity {quantity} {state} skip reasons {skip_reasons!r} for {ticker}. Expected "
                         "quantity 0 on a skipped signal and above 0 on a taken one")
    skip_ids = _skip_reason_ids(conn, skip_reasons)
    first_seen = pd.Timestamp(generated_at).tz_convert(NEW_YORK).date()
    ticker_id = get_or_create_ticker(conn, ticker, first_seen)
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO signals (side, time_frame, holding_type, quantity, stop_price, target_price, reason, "
        "generated_at, taken, [source], strategy_version, git_commit, market_data_plan, data_feed, strategy_id, "
        "ticker_id, primary_skip_reason_id, feature_version, model_version, probability) "
        "OUTPUT INSERTED.signal_id "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (side, time_frame, holding_type, quantity, stop_price, target_price, reason, to_db_time(generated_at),
         not skip_ids, source, strategy_version, git_commit, market_data_plan, data_feed, strategy_id,
         ticker_id, skip_ids[0] if skip_ids else None, feature_version, model_version, probability),
    )
    signal_id = cursor.fetchone()[0]
    for skip_reason_id in skip_ids:
        cursor.execute("INSERT INTO signal_skip_reasons (signal_id, skip_reason_id) VALUES (?, ?)",
                       (signal_id, skip_reason_id))
    db_log.debug(f"signals saved: {side} {ticker} as signal_id {signal_id}")
    return signal_id

def insert_signal_features(conn, signal_id: int, features: dict) -> int:
    """Save one signal_features row per feature, in one statement since the order waits for it; doesn't commit

    Parameters:
        conn (Connection): An open database connection
        signal_id (int): The signal they were built for
        features (dict): {name: finite float}, already checked by the feature builder

    Returns:
        How many rows were saved
    """
    cursor = conn.cursor()
    rows = list(features.items())
    for start in range(0, len(rows), FEATURES_PER_INSERT):
        batch = rows[start:start + FEATURES_PER_INSERT]
        marks = ", ".join(["(?, ?, ?)"] * len(batch))
        values = [item for name, value in batch for item in (signal_id, name, value)]
        cursor.execute(f"INSERT INTO signal_features (signal_id, [name], [value]) VALUES {marks}", values)
    return len(rows)
