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

    Read from Alpaca the first time a count is needed, else the fallback (the risk snapshot's), else there's no
    count. Every sell sent lowers it, so no two sells in a cycle sell the same shares. A ticker is spent while a
    sell of it is on its way and not yet counted (sending, then sold): if that close fails partway, its count stays
    unknown (not zero) and nothing more of it is sold this cycle; its positions wait for the next sweep. A close
    that fails before anything was sent leaves the count right, so the ticker's other positions still close.

    Once a count was needed, source says where it came from ("alpaca", "snapshot" or "none"; None before) and
    problem why Alpaca's wasn't used.
    """

    def __init__(self, broker, fallback: dict | None = None):
        self.broker, self.fallback = broker, fallback
        self.counts, self.spent, self._asked = None, set(), False
        self.source, self.problem = None, None

    def unusable(self, ticker: str) -> str | None:
        """Return why the ticker can't be sold from the count this cycle

        Parameters:
            ticker (str): The ticker

        Returns:
            "spent", "broker_unavailable" (no count), or None if it can be sold
        """
        if ticker in self.spent:
            return "spent"
        return "broker_unavailable" if self._read() is None else None

    def available(self, ticker: str) -> int | None:
        """Return the ticker's count

        Parameters:
            ticker (str): The ticker

        Returns:
            The shares (0 if Alpaca holds none), or None if the count is unusable
        """
        return None if self.unusable(ticker) else self.counts.get(ticker, 0)

    def check(self) -> str:
        """Read the counts if no sell asked for them yet (Alpaca once per cycle)

        Returns:
            Where they came from: "alpaca", "snapshot" or "none"
        """
        self._read()
        return self.source

    def sending(self, ticker: str):
        """Mark a sell of the ticker as on its way: the ticker is spent until sold confirms how much went out

        Parameters:
            ticker (str): The ticker
        """
        self.spent.add(ticker)

    def sold(self, ticker: str, quantity: int):
        """Count a sell that's out and lift the sending mark

        Parameters:
            ticker (str): The ticker
            quantity (int): The shares sent; 0 if Alpaca refused the sell
        """
        counts = self._read()
        counts[ticker] = counts.get(ticker, 0) - quantity
        self.spent.discard(ticker)

    def _read(self) -> dict | None:
        """Return the counts, asking Alpaca the first time"""
        if not self._asked:
            self._asked = True
            try:
                self.counts = dict(self.broker.get_positions())
                self.source = "alpaca"
            except (BrokerUnavailable, *UNREADABLE_ERRORS) as error:
                self.counts = None if self.fallback is None else dict(self.fallback)
                self.source = "none" if self.fallback is None else "snapshot"
                self.problem = f"{type(error).__name__}: {error}"
                then = "no sells this cycle" if self.fallback is None else "selling from the snapshot's count"
                trades_log.warning(f"No share counts from Alpaca ({self.problem}); {then}")
            except Exception as error:
                self.source, self.problem = "none", f"{type(error).__name__}: {error}"
                raise
        return self.counts
