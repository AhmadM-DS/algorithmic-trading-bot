"""
test_monitoring_modes.py
Unit tests for spotting strategy mode changes (MON-13, 6.5b D6): what changed since the last saved mode, and the
bot_events detail that records it
"""

#Local Imports
from monitoring import ModeChange, mode_changes, mode_detail, mode_of

CURRENT = {"momentum": (1, "live"), "scout": (2, "shadow"), "retired": (3, "off")}

def test_changed_mode_is_found_with_its_old_and_new_mode():
    """Return a change for each strategy whose mode isn't the one last saved"""

    changes = mode_changes(CURRENT, {1: "shadow", 2: "shadow", 3: "off"})

    assert changes == [ModeChange(1, "momentum", "shadow", "live")]

def test_strategy_with_no_saved_mode_gets_a_starting_change():
    """Return a change with no old mode for a strategy never saved (its first load, saved without a message)"""

    changes = mode_changes(CURRENT, {1: "live", 3: "off"})

    assert changes == [ModeChange(2, "scout", None, "shadow")]

def test_nothing_changed_returns_nothing():
    """Return no change when every mode matches"""

    assert mode_changes(CURRENT, {1: "live", 2: "shadow", 3: "off"}) == []

def test_mode_detail_reads_back_to_the_new_mode():
    """Save "momentum: shadow -> live" (and "none" for a first load) and read the new mode back"""
    detail = mode_detail(ModeChange(1, "momentum", "shadow", "live"))
    first = mode_detail(ModeChange(2, "scout", None, "shadow"))

    assert (detail, first) == ("momentum: shadow -> live", "scout: none -> shadow")
    assert (mode_of(detail), mode_of(first), mode_of("unreadable"), mode_of(None)) == ("live", "shadow", None, None)
