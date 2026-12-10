"""
strategies
Trading strategies: closed candles in, a buy or sell signal out, checked and loaded at startup
"""

#Local Imports
from strategies.base import Strategy
from strategies.registry import load_strategies, skip_alert
from strategies.signals import Signal

ALL = []
