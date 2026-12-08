"""
summaries.py
The daily summaries (MON-2, MON-13): when each is due after the close, one message per asset, and the bot_events
detail that records it went out
"""

#Standard Library
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from typing import NamedTuple

#Local Imports
from data import session_times
from logger import health_log
from monitoring.digests import NEW_YORK, asset_of, counted, each_kind, send_each
from storage.digests import (data_health_counts, day_events, day_results, fill_counts, rate_limit_low,
                             shadow_results)
from storage.events import DIGEST_SENT, insert_bot_event, last_digests

READY = "ready"
LATE = "late"
SUMMARY_KINDS = ("summary_trades", "summary_shadow")
SUMMARY_EVENTS = ("restart_reason", "job_failed", "kill_switch", "drawdown_limit", "daily_halt_day",
                  "daily_halt_swing", "mode_changed")
"""The bot_events a trades summary lists (6.5b D5): restarts and deploys, failed jobs, halts, the kill switch and
mode changes"""
_LATE_NOTES = {"summary_trades": "Audit not finished; numbers may change.",
               "summary_shadow": "Labeler not finished; numbers may change."}

class SummaryFacts(NamedTuple):
    """What one day's summaries report, read once: fills, closed positions, shadow buys, events, the bot's rate-limit
    peak (least left, most calls) and data checks by status"""
    day: date
    fills: list
    results: list
    shadow: list
    events: list
    rate_limit: tuple
    data_checks: dict

def summary_due(calendar: dict, now: datetime, sent_day: date | None, ready: bool, latest: time) -> str | None:
    """Return whether today's summary of one kind is due: READY once its job finished after the close, LATE at
    SUMMARY_LATEST_TIME if it still hasn't, else None (6.5b D5)

    Parameters:
        calendar (dict): Trading days from get_calendar
        now (datetime): The time now, timezone-aware
        sent_day (date | None): The New York date of the last summary of this kind sent, None when none was
        ready (bool): True once today's audit (trades) or labeler run (shadow) finished
        latest (time): SUMMARY_LATEST_TIME, New York

    Returns:
        READY, LATE or None (before the close, on a day the market doesn't open, or already sent today)
    """
    _, close_at = session_times(calendar, now)
    today = now.astimezone(NEW_YORK).date()
    if close_at is None or now < close_at or sent_day == today:
        return None
    if ready:
        return READY
    return LATE if now >= datetime.combine(today, latest, NEW_YORK) else None

def _pnl(total) -> str:
    """Return a P/L for a summary line: "unknown" when a closed position had none"""
    return "unknown" if total is None else f"{total:.2f}"

def _trades_lines(facts: SummaryFacts, asset: str, asset_classes: dict) -> list:
    """Return one asset's strategy lines: fills by side, positions closed, wins and P/L (unknown when a closed
    position has no realized P/L)"""
    sides = defaultdict(lambda: {"buy": 0, "sell": 0})
    for row in facts.fills:
        if asset_of(asset_classes, row.strategy, row.holding_type) == asset:
            sides[row.strategy][row.side] += row.fills
    results = defaultdict(lambda: [0, 0, 0])
    for row in facts.results:
        if asset_of(asset_classes, row.strategy, row.holding_type) == asset:
            totals = results[row.strategy]
            totals[0] += row.closed
            totals[1] += row.wins
            totals[2] = None if totals[2] is None or row.realized_pnl is None else totals[2] + row.realized_pnl
    lines = []
    for strategy in sorted(set(sides) | set(results)):
        buys, sells = sides[strategy]["buy"], sides[strategy]["sell"]
        closed, wins, pnl = results[strategy]
        lines.append(f"{strategy}: {counted(buys, 'buy')}, {counted(sells, 'sell')}; {closed} closed, {wins} won; "
                     f"P/L {_pnl(pnl)}")
    return lines or ["No trades today."]

def _bot_lines(facts: SummaryFacts) -> list:
    """Return the bot-wide lines: the rate-limit peak, data checks by status and the day's events"""
    lines = []
    least_left, most_calls = facts.rate_limit
    if least_left is not None or most_calls is not None:
        lines.append(f"Rate limit: least {least_left} calls left, most {most_calls} calls a minute")
    if facts.data_checks:
        lines.append("Data checks: " + ", ".join(f"{number} {status}"
                                                 for status, number in sorted(facts.data_checks.items())))
    if facts.events:
        lines.append("Events:\n" + "\n".join(f"- {event_type}: {details}" for event_type, details in facts.events))
    return lines

def _shadow_lines(facts: SummaryFacts, asset: str, asset_classes: dict) -> list:
    """Return one asset's shadow lines: each strategy's shadow buys and their simulated outcomes"""
    lines = []
    for row in sorted(facts.shadow):
        if asset_of(asset_classes, row.strategy, row.holding_type) != asset:
            continue
        lines.append(f"{row.strategy}: {counted(row.buys, 'buy')}: {row.wins} won, {row.losses} lost, "
                     f"{row.waiting} waiting, {row.off_list} off the list; exits: {row.take_profit} take profit, "
                     f"{row.stop_loss} stop loss, {row.end_of_day} end of day")
    return lines or ["No shadow buys today."]

def summary_messages(kind: str, facts: SummaryFacts, late: bool, asset_classes: dict, strategy_assets) -> dict:
    """Return one summary message per asset: every asset with something today and every loaded strategy's asset,
    so a quiet day still says so (6.5b D5)

    The trades summary lists each strategy's fills, closed positions, wins and P/L (from v_strategy_daily_pnl), then
    the bot's rate-limit peak, data checks and the day's events; the shadow summary lists each strategy's shadow buys
    and their simulated outcomes. A late summary says what isn't finished.

    Parameters:
        kind (str): One of SUMMARY_KINDS
        facts (SummaryFacts): The day's facts
        late (bool): True when sent at SUMMARY_LATEST_TIME before its job finished
        asset_classes (dict): {strategy name: ASSET_CLASS} of the loaded strategies
        strategy_assets (iterable): The assets of the loaded strategies

    Returns:
        {asset: message}
    """
    trades = kind == "summary_trades"
    rows = (facts.fills + facts.results) if trades else facts.shadow
    assets = set(strategy_assets) | {asset_of(asset_classes, row.strategy, row.holding_type) for row in rows}
    heading = f"{'Daily summary' if trades else 'Shadow summary'} {facts.day:%Y-%m-%d}"
    messages = {}
    for asset in sorted(assets):
        lines = ([*_trades_lines(facts, asset, asset_classes), *_bot_lines(facts)] if trades
                 else _shadow_lines(facts, asset, asset_classes))
        if late:
            lines.append(_LATE_NOTES[kind])
        messages[asset] = "\n".join([heading, *lines])
    return messages

def summary_detail(kind: str, day: date, assets) -> str:
    """Return the bot_events detail saved when a summary goes out, e.g. "summary_trades 2026-11-25: day"

    Parameters:
        kind (str): One of SUMMARY_KINDS
        day (date): The New York date it covers
        assets (iterable): The assets a message went to

    Returns:
        The detail text; summary_day reads its date back
    """
    return f"{kind} {day:%Y-%m-%d}: {', '.join(assets)}"

def summary_day(detail: str | None) -> date | None:
    """Return the date a summary's detail records; None when it can't be read

    Parameters:
        detail (str | None): A detail from summary_detail

    Returns:
        The New York date, or None
    """
    try:
        return datetime.strptime(detail.split(" ")[1].rstrip(":"), "%Y-%m-%d").date()
    except (AttributeError, TypeError, ValueError, IndexError):
        return None

def summaries_sent(conn) -> dict:
    """Return the New York date of the last summary of each kind, read from bot_events (6.5b D2)

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {kind: date} for each of SUMMARY_KINDS whose last detail could be read (one that can't is logged, and
        today's summary of that kind may go out again)
    """
    days = {}
    for kind, detail in last_digests(conn).items():
        if kind not in SUMMARY_KINDS:
            continue
        days[kind] = summary_day(detail)
        if days[kind] is None:
            health_log.warning(f"Couldn't read the last {kind} detail {detail!r}; today's {kind} may go out again")
    return {kind: day for kind, day in days.items() if day is not None}

def _read_facts(conn, day: date, kind: str) -> SummaryFacts:
    """Read what one kind's summary reports for a New York date, midnight to midnight (the other kind's facts are
    left empty, so a reader only one kind needs can't stop the other)"""
    start = datetime.combine(day, time(0), NEW_YORK)
    end = datetime.combine(day + timedelta(days=1), time(0), NEW_YORK)
    if kind == "summary_shadow":
        return SummaryFacts(day=day, fills=[], results=[], shadow=shadow_results(conn, start, end), events=[],
                            rate_limit=(None, None), data_checks={})
    return SummaryFacts(day=day, fills=fill_counts(conn, start, end), results=day_results(conn, day), shadow=[],
                        events=day_events(conn, start, end, SUMMARY_EVENTS),
                        rate_limit=rate_limit_low(conn, start, end), data_checks=data_health_counts(conn, start, end))

def send_summaries(conn, calendar: dict, now: datetime, sent: dict, ready: dict, latest: time, asset_classes: dict,
                   strategy_assets, notify) -> dict:
    """Send each kind's summary when it's due: save its digest_sent row and commit first, then send one message per
    asset, so a failed save sends nothing and the next tick tries again (6.5b D2, D5); a kind that fails doesn't stop
    the other, and the first failure is raised once both were tried. With no strategy loaded and nothing to say,
    nothing is saved or sent; it's only remembered in what this returns.

    Parameters:
        conn (Connection): An open database connection; this function commits
        calendar (dict): Trading days from get_calendar
        now (datetime): The time now, timezone-aware
        sent (dict): {kind: New York date of its last summary}, from summaries_sent or the last call
        ready (dict): {kind: True once today's audit (summary_trades) or labeler run (summary_shadow) finished}
        latest (time): SUMMARY_LATEST_TIME
        asset_classes (dict): {strategy name: ASSET_CLASS} of the loaded strategies
        strategy_assets (iterable): The assets of the loaded strategies
        notify (callable): Sends (kind, message, asset) like notifications.send

    Returns:
        sent with each kind sent today
    """
    sent = dict(sent)

    def one(kind):
        due = summary_due(calendar, now, sent.get(kind), ready.get(kind, False), latest)
        if due is None:
            return
        today = now.astimezone(NEW_YORK).date()
        messages = summary_messages(kind, _read_facts(conn, today, kind), due == LATE, asset_classes,
                                    strategy_assets)
        if messages:
            insert_bot_event(conn, DIGEST_SENT, summary_detail(kind, today, sorted(messages)))
            conn.commit()
            send_each(kind, messages, notify)
        sent[kind] = today

    each_kind(conn, SUMMARY_KINDS, one)
    return sent
