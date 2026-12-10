"""
exits
Close positions safely: one for a signal sell, and every position that's due once per cycle
"""

#Local Imports
from exits.close import ExitResult, close_position, remaining_shares
from exits.shares import ShareBook
from exits.sweep import ExitReport, close_time, run_exits
from exits.watch import ExitWatch
