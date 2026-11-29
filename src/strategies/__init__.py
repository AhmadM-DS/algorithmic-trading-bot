"""
strategies
The Strategy base class, the Signal it returns, and loading strategies at startup
"""

#Local Imports
from strategies.base import Strategy
from strategies.registry import load_strategies, skip_alert
from strategies.signals import Signal
