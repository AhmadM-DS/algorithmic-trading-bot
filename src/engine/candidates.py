"""
candidates.py
Hold a Candidate: one signal with the strategy that made it, on its way to risk and the pre-order checks
"""

#Standard Library
from dataclasses import dataclass, field

#Local Imports
from ml import FeatureSet, Verdict
from strategies import Signal

@dataclass(frozen=True)
class Candidate:
    """One signal this cycle, with its strategy's name and id, its features and the entry model's verdict

    The verdict is set on a buy just before its review; it's None on sells, saved as no model.
    """
    strategy: str
    strategy_id: int
    signal: Signal
    features: FeatureSet = field(default_factory=FeatureSet)
    verdict: Verdict | None = None
