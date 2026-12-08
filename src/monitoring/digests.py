"""
digests.py
The hourly digests (MON-2): which window of today's session is due, one message per asset for it, and the
bot_events detail that records it went out
"""

#Standard Library
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

#Local Imports
from config.constants import MARKET_TIME_ZONE
from data import session_times
from logger import health_log
from notifications import feed
from storage.connections import rollback_quietly
from storage.digests import fill_counts, open_position_counts, signal_counts
from storage.events import DIGEST_SENT, insert_bot_event, last_digests

NEW_YORK = ZoneInfo(MARKET_TIME_ZONE)
SHADOW = "shadow"
DIGEST_KINDS = ("trades", "shadowing")
_HEADINGS = {"trades": "Trades", "shadowing": "Shadow signals"}

def _last_boundary(now: datetime, minutes: int) -> datetime:
    """Return the latest New York wall-clock time at or before now that is a whole number of windows after midnight"""
    local = now.astimezone(NEW_YORK)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    since = (local - midnight) // timedelta(minutes=minutes)
    return (midnight + since * timedelta(minutes=minutes)).astimezone(now.tzinfo)

def digest_window(calendar: dict, now: datetime, sent_until: datetime | None, minutes: int) -> tuple | None:
    """Return the window of today's session a digest is due for, or None

    Windows end on New York times a whole number of DIGEST_MINUTES after midnight (on the hour for 60), clipped to
    the open and the close; after the close the last one ends at the close. A window starts where the last digest
    sent today ended, so hours missed earlier today go out as one window; a digest from an earlier day is never
    caught up (6.5b D2, D4).

    Parameters:
        calendar (dict): Trading days from get_calendar
        now (datetime): The time now, timezone-aware
        sent_until (datetime | None): Where the last digest sent ended, None when none was
        minutes (int): DIGEST_MINUTES

    Returns:
        (start, end) as UTC datetimes, or None when the market doesn't open today or no new boundary has passed
    """
    open_at, close_at = session_times(calendar, now)
    if open_at is None:
        return None
    end = close_at if now >= close_at else _last_boundary(now, minutes)
    start = open_at if sent_until is None or sent_until < open_at else sent_until
    return (start, end) if end > start else None

def counted(number: int, word: str) -> str:
    """Return "1 buy" or "2 buys" """
    return f"{number} {word}" if number == 1 else f"{number} {word}s"

def _heading(kind: str, window: tuple) -> str:
    """Return a digest's first line, e.g. "Trades 10:00-11:00 ET" """
    start, end = (moment.astimezone(NEW_YORK) for moment in window)
    return f"{_HEADINGS[kind]} {start:%H:%M}-{end:%H:%M} ET"

def _trades_lines(fills: list, signals: list, open_positions: dict) -> list:
    """Return the trades lines for one asset: each strategy's buys, sells and open positions, then what wasn't taken"""
    sides = defaultdict(lambda: {"buy": 0, "sell": 0})
    for row in fills:
        sides[(row.strategy, row.holding_type)][row.side] += row.fills
    lines = [f"{strategy}: {counted(counts['buy'], 'buy')}, {counted(counts['sell'], 'sell')}, "
             f"{open_positions.get((strategy, holding_type), 0)} open"
             for (strategy, holding_type), counts in sorted(sides.items())]
    reasons = defaultdict(lambda: defaultdict(int))
    for row in signals:
        reasons[row.strategy][row.skip_reason] += row.signals
    if reasons:
        lines.append("Not taken: " + "; ".join(
            f"{strategy}: " + ", ".join(f"{number} {reason}" for reason, number in sorted(by_reason.items()))
            for strategy, by_reason in sorted(reasons.items())))
    return lines

def _shadowing_lines(signals: list) -> list:
    """Return the shadowing lines for one asset: each strategy's shadow buys and sells"""
    sides = defaultdict(lambda: {"buy": 0, "sell": 0})
    for row in signals:
        sides[row.strategy][row.side] += row.signals
    return [f"{strategy}: {counted(counts['buy'], 'buy')}, {counted(counts['sell'], 'sell')}"
            for strategy, counts in sorted(sides.items())]

def asset_of(asset_classes: dict, strategy: str, holding_type: str) -> str:
    """Return the routing asset of one strategy's rows; a strategy not loaded (manual, unknown, retired) is a stock

    Parameters:
        asset_classes (dict): {strategy name: ASSET_CLASS} of the loaded strategies
        strategy (str): The strategy's name
        holding_type (str): The rows' holding type

    Returns:
        One of ASSETS
    """
    return feed(holding_type, asset_classes.get(strategy, "stock"))

def digest_messages(kind: str, window: tuple, fills: list, signals: list, open_positions: dict,
                    asset_classes: dict) -> dict:
    """Return one digest message per asset that had something in the window (6.5b D3, D7)

    trades: each strategy's fills and open positions, then the signals not taken for a reason other than shadow;
    shadowing: each strategy's shadow signals. A quiet asset gets no message.

    Parameters:
        kind (str): One of DIGEST_KINDS
        window (tuple): (start, end) from digest_window
        fills (list): FillCount rows for the window
        signals (list): SignalCount rows for the window
        open_positions (dict): {(strategy, holding_type): open positions} now
        asset_classes (dict): {strategy name: ASSET_CLASS} of the loaded strategies

    Returns:
        {asset: message}
    """
    by_asset = defaultdict(lambda: ([], []))
    shadow = kind == "shadowing"
    for row in [] if shadow else fills:
        by_asset[asset_of(asset_classes, row.strategy, row.holding_type)][0].append(row)
    for row in signals:
        if (row.skip_reason == SHADOW) == shadow:
            by_asset[asset_of(asset_classes, row.strategy, row.holding_type)][1].append(row)
    messages = {}
    for asset, (asset_fills, asset_signals) in by_asset.items():
        lines = (_shadowing_lines(asset_signals) if shadow
                 else _trades_lines(asset_fills, asset_signals, open_positions))
        messages[asset] = "\n".join([_heading(kind, window), *lines])
    return messages

def digest_detail(kind: str, window: tuple, assets) -> str:
    """Return the bot_events detail saved when a digest goes out, e.g. "trades 2026-11-25 10:00-11:00 ET: day"

    Parameters:
        kind (str): One of DIGEST_KINDS
        window (tuple): (start, end) from digest_window
        assets (iterable): The assets a message went to

    Returns:
        The detail text; sent_until reads its end back
    """
    start, end = (moment.astimezone(NEW_YORK) for moment in window)
    return f"{kind} {start:%Y-%m-%d} {start:%H:%M}-{end:%H:%M} ET: {', '.join(assets)}"

def sent_until(detail: str | None) -> datetime | None:
    """Return the end of the window a digest_sent detail records, as UTC; None when it can't be read

    Parameters:
        detail (str | None): A detail from digest_detail

    Returns:
        A timezone-aware UTC datetime, or None
    """
    try:
        _, day, times = detail.split(" ")[:3]
        end = datetime.strptime(f"{day} {times.split('-')[1]}", "%Y-%m-%d %H:%M")
    except (AttributeError, TypeError, ValueError, IndexError):
        return None
    return end.replace(tzinfo=NEW_YORK).astimezone(ZoneInfo("UTC"))

def send_each(kind: str, messages: dict, notify):
    """Send each asset's message; one whose send raises is logged and the others still go

    Parameters:
        kind (str): The kind they're sent as
        messages (dict): {asset: message}
        notify (callable): Sends (kind, message, asset) like notifications.send
    """
    for asset, message in sorted(messages.items()):
        try:
            notify(kind, message, asset)
        except Exception:
            health_log.exception(f"The {asset} {kind} message wasn't sent: {message}")

def each_kind(conn, kinds, run):
    """Run run(kind) for each kind; one that raises is rolled back and logged and the others still run, then the
    first error is raised so the job's failure is alerted

    Parameters:
        conn (Connection): The connection run uses
        kinds (iterable): The kinds, in order
        run (callable): run(kind) sends one kind's messages
    """
    problems = []
    for kind in kinds:
        try:
            run(kind)
        except Exception as error:
            rollback_quietly(conn, f"the {kind} messages")
            health_log.exception(f"The {kind} messages failed; the other kinds still go")
            problems.append(error)
    if problems:
        raise problems[0]

def digests_sent(conn) -> dict:
    """Return where the last digest of each kind ended, read from bot_events (6.5b D2)

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {kind: end as UTC datetime} for each of DIGEST_KINDS whose last detail could be read (one that can't is
        logged and starts again at the open)
    """
    ends = {}
    for kind, detail in last_digests(conn).items():
        if kind not in DIGEST_KINDS:
            continue
        ends[kind] = sent_until(detail)
        if ends[kind] is None:
            health_log.warning(f"Couldn't read the last {kind} digest_sent detail {detail!r}; today's {kind} digests "
                               "start again at the open")
    return {kind: end for kind, end in ends.items() if end is not None}

def send_digests(conn, calendar: dict, now: datetime, sent: dict, minutes: int, asset_classes: dict,
                 notify) -> dict:
    """Send each kind's digest when a window is due: save its digest_sent row and commit first, then send one message
    per asset, so a failed save sends nothing and the next tick tries again (6.5b D2, D4, D7); a kind that fails
    doesn't stop the other, and the first failure is raised once both were tried

    A quiet window saves and sends nothing; it's only remembered in what this returns.

    Parameters:
        conn (Connection): An open database connection; this function commits
        calendar (dict): Trading days from get_calendar
        now (datetime): The time now, timezone-aware
        sent (dict): {kind: where its last digest ended}, from digests_sent or the last call
        minutes (int): DIGEST_MINUTES
        asset_classes (dict): {strategy name: ASSET_CLASS} of the loaded strategies
        notify (callable): Sends (kind, message, asset) like notifications.send

    Returns:
        sent with each kind's handled window end
    """
    sent = dict(sent)

    def one(kind):
        window = digest_window(calendar, now, sent.get(kind), minutes)
        if window is None:
            return
        fills = fill_counts(conn, *window) if kind == "trades" else []
        open_positions = open_position_counts(conn) if kind == "trades" else {}
        messages = digest_messages(kind, window, fills, signal_counts(conn, *window), open_positions, asset_classes)
        if messages:
            insert_bot_event(conn, DIGEST_SENT, digest_detail(kind, window, sorted(messages)))
            conn.commit()
            send_each(kind, messages, notify)
        sent[kind] = window[1]

    each_kind(conn, DIGEST_KINDS, one)
    return sent
