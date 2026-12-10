"""
modes.py
Strategy mode changes: each change since the last saved mode, saved in bot_events and announced in routine
"""

#Standard Library
from typing import NamedTuple

#Local Imports
from logger import health_log
from storage.events import MODE_CHANGED, insert_bot_event, last_modes
from storage.strategies import get_strategy_rows

ARROW = " -> "
UNKNOWN = "unknown"
"""The last mode of a strategy whose saved row can't be read: its next mode is saved and said as a change"""

class ModeChange(NamedTuple):
    """One strategy's mode change; old is None the first time the strategy is seen"""
    strategy_id: int
    strategy: str
    old: str | None
    new: str

def mode_changes(current: dict, last: dict) -> list:
    """Return each strategy whose mode isn't the one last saved, in name order

    Parameters:
        current (dict): {name: (strategy_id, mode)} from the strategies table now
        last (dict): {strategy_id: mode} last saved

    Returns:
        A list of ModeChange
    """
    return [ModeChange(strategy_id, name, last.get(strategy_id), mode)
            for name, (strategy_id, mode) in sorted(current.items()) if last.get(strategy_id) != mode]

def mode_detail(change: ModeChange) -> str:
    """Return the bot_events detail of one change

    Parameters:
        change (ModeChange): The change

    Returns:
        e.g. "momentum: shadow -> live" ("none" as the old mode on a first load)
    """
    return f"{change.strategy}: {change.old or 'none'}{ARROW}{change.new}"

def mode_of(detail: str | None) -> str | None:
    """Return the new mode a mode_changed detail records

    Parameters:
        detail (str | None): A detail from mode_detail

    Returns:
        The mode, or None when it can't be read
    """
    if detail is None or ARROW not in detail:
        return None
    return detail.rsplit(ARROW, 1)[1].strip() or None

def saved_modes(conn) -> dict:
    """Return each strategy's last saved mode, read from bot_events

    Parameters:
        conn (Connection): An open database connection

    Returns:
        {strategy_id: mode}; a detail that can't be read is logged and gives UNKNOWN, so the strategy's next mode is
        announced as a change, not saved quietly as a first load
    """
    modes = {}
    for strategy_id, detail in last_modes(conn).items():
        modes[strategy_id] = mode_of(detail)
        if modes[strategy_id] is None:
            health_log.warning(f"Couldn't read strategy {strategy_id}'s last mode_changed detail {detail!r}; its "
                               "mode is saved again")
            modes[strategy_id] = UNKNOWN
    return modes

def record_modes(conn, known: dict, notify) -> dict:
    """Save a mode_changed row for each strategy whose mode changed since known and commit, then announce them

    One routine message per real change; a strategy's first row is saved without one.

    Parameters:
        conn (Connection): An open database connection; this function commits
        known (dict): {strategy_id: mode} from saved_modes or the last call
        notify (callable): Sends (kind, message) like notifications.send

    Returns:
        {strategy_id: mode} now
    """
    rows = get_strategy_rows(conn)
    changes = mode_changes({name: (row["strategy_id"], row["mode"]) for name, row in rows.items()}, known)
    if not changes:
        return dict(known)
    for change in changes:
        insert_bot_event(conn, MODE_CHANGED, mode_detail(change), change.strategy_id)
    conn.commit()
    for change in changes:
        if change.old is not None:
            notify("routine", f"Strategy {change.strategy} switched from {change.old} to {change.new}.")
    return {**known, **{change.strategy_id: change.new for change in changes}}
