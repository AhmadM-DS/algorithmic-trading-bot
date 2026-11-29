"""
strategies
The Strategy base class, the Signal it returns, loading strategies at startup, and ALL: every strategy class the bot
runs
"""

#Local Imports
from strategies.base import Strategy
from strategies.registry import load_strategies, skip_alert
from strategies.signals import Signal

ALL = []
