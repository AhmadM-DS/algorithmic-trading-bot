"""
test_engine_failed_writes.py
Unit tests for FailedWrites: a save that failed this cycle can't be cleared until the next
"""

#Third Party Libraries
import pytest

#Local Imports
from engine import CycleState
from engine.saving import FailedWrites

def _remove(writes):
    """Clear orders with remove"""
    writes.remove("orders")

def _pop(writes):
    """Clear a name with pop"""
    writes.pop()

def _clear(writes):
    """Clear every name with clear"""
    writes.clear()

def _isub(writes):
    """Clear orders with -="""
    writes -= {"orders"}

def _intersection(writes):
    """Clear every name with intersection_update"""
    writes.intersection_update(set())

def _iand(writes):
    """Clear every name with &="""
    writes &= set()

def _symmetric(writes):
    """Clear orders with symmetric_difference_update"""
    writes.symmetric_difference_update({"orders"})

def _ixor(writes):
    """Clear orders with ^="""
    writes ^= {"orders"}

REMOVERS = [_remove, _pop, _clear, _isub, _intersection, _iand, _symmetric, _ixor]

def test_a_name_added_this_cycle_is_not_cleared_until_the_next():
    """Keep a name added this cycle through discard and difference_update, and clear it after new_cycle"""
    writes = FailedWrites()
    writes.new_cycle()
    writes.add("orders")
    writes.add("signals")

    writes.discard("orders")
    writes.difference_update({"signals"})
    kept = set(writes)
    writes.new_cycle()
    writes.discard("orders")
    writes.difference_update({"signals"})

    assert (kept, set(writes)) == ({"orders", "signals"}, set())

def test_a_name_failing_before_this_cycle_clears_now():
    """Clear a name that was already failing when the cycle began"""
    writes = FailedWrites({"orders", "order_answers"})
    writes.new_cycle()

    writes.difference_update({"orders", "order_answers"})

    assert writes == set()

def test_added_this_cycle_names_only_this_cycles_failures():
    """Name only the saves that failed since the cycle began"""
    writes = FailedWrites({"signals"})
    writes.new_cycle()
    writes.add("orders")

    assert writes.added_this_cycle("orders") and not writes.added_this_cycle("signals")

@pytest.mark.parametrize("remover", REMOVERS)
def test_every_removing_set_method_keeps_a_name_added_this_cycle(remover):
    """Keep a name added this cycle whichever set method tries to remove it (pop finds nothing it may take)"""
    writes = FailedWrites()
    writes.new_cycle()
    writes.add("orders")

    try:
        remover(writes)
    except KeyError:
        pass

    assert writes == {"orders"}

@pytest.mark.parametrize("remover", REMOVERS)
def test_every_removing_set_method_clears_a_name_from_before_this_cycle(remover):
    """Clear a name that was failing before the cycle began through any removing set method"""
    writes = FailedWrites({"orders"})
    writes.new_cycle()

    remover(writes)

    assert writes == set()

def test_in_place_union_marks_names_as_added_this_cycle():
    """Count a name added with |= as added this cycle, as add does"""
    writes = FailedWrites()
    writes.new_cycle()

    writes |= {"orders"}

    assert writes.added_this_cycle("orders") and type(writes) is FailedWrites

def test_cycle_state_given_a_plain_set_keeps_it_as_failed_writes():
    """Turn a plain set given to CycleState into FailedWrites, so the cycle can start with it"""
    state = CycleState(failed_writes={"orders"})

    assert (type(state.failed_writes), state.failed_writes) == (FailedWrites, {"orders"})
