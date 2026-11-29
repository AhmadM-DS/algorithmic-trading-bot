"""
shares.py
Hold one cycle's Alpaca share count: read once, lowered by every sell sent, and tickers whose count is spent
"""

#Local Imports
from errors import UNREADABLE_ERRORS
from execution.broker import BrokerUnavailable
from logger import trades_log

class ShareBook:
    """Alpaca's share counts for one cycle, shared by every sell in it (the exit sweep's and the signal sells)

    Read from Alpaca the first time a count is needed; if Alpaca can't answer (or its answer can't be read), the
    fallback (the risk snapshot's, read earlier this cycle) is used, else there's no count. Every sell sent lowers
    it, because Alpaca's count doesn't drop until the sell fills, so no two sells in a cycle sell the same shares.
    A ticker is spent while a sell of it is on its way and not yet counted (sending, then sold): if that close
    fails partway, a sell may be out that the count wasn't lowered for, so its count stays unknown (not zero) and
    nothing more of it is sold this cycle; its positions are left for the next sweep. A close that fails before
    anything was sent leaves the count right, so the ticker's other positions still close.
    """

    def __init__(self, broker, fallback: dict | None = None):
        self.broker, self.fallback = broker, fallback
        self.counts, self.spent, self._asked = None, set(), False

    def unusable(self, ticker: str) -> str | None:
        """Return why the ticker can't be sold from the count this cycle: "spent", "broker_unavailable" (no
        count), or None if it can"""
        if ticker in self.spent:
            return "spent"
        return "broker_unavailable" if self._read() is None else None

    def available(self, ticker: str) -> int | None:
        """Return the ticker's count (0 if Alpaca holds none), or None if it's unusable"""
        return None if self.unusable(ticker) else self.counts.get(ticker, 0)

    def sending(self, ticker: str):
        """Mark a sell of the ticker as on its way: the ticker is spent until sold confirms how much went out"""
        self.spent.add(ticker)

    def sold(self, ticker: str, quantity: int):
        """Count a sell that's out (0 if Alpaca refused it) and lift the sending mark"""
        counts = self._read()
        counts[ticker] = counts.get(ticker, 0) - quantity
        self.spent.discard(ticker)

    def _read(self) -> dict | None:
        """Return the counts, asking Alpaca the first time"""
        if not self._asked:
            self._asked = True
            try:
                self.counts = dict(self.broker.get_positions())
            except (BrokerUnavailable, *UNREADABLE_ERRORS) as error:
                self.counts = None if self.fallback is None else dict(self.fallback)
                then = "no sells this cycle" if self.fallback is None else "selling from the snapshot's count"
                trades_log.warning(f"No share counts from Alpaca ({type(error).__name__}: {error}); {then}")
        return self.counts
