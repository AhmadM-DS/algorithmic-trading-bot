"""
candidates.py
Hold a Candidate: one signal with the strategy that made it, on its way to risk and the pre-order checks
"""

#Standard Library
from dataclasses import dataclass, field

#Local Imports
from ml import FeatureSet
from strategies import Signal

@dataclass(frozen=True)
class Candidate:
    """One signal this cycle, with the strategy's name (for messages) and id (for risk and storage), and the
    features built for it"""
    strategy: str
    strategy_id: int
    signal: Signal
    features: FeatureSet = field(default_factory=FeatureSet)
