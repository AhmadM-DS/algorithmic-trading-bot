"""
labels
Outcome labels for signals: the shadow labeler simulates each shadow buy on the candles after it
"""

#Local Imports
from labels.labeler import LabelRun, label_alerts, label_shadow_buys
from labels.rules import SimulatedLabel, expired, simulate, skip_reason
from labels.walk import LABEL_VERSION, Exit, label_pnl, walk
