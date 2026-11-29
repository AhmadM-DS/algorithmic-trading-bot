"""
errors.py
Remember which strategy failed on which ticker, so the cycle alerts once when it starts and once when it ends
"""

#Local Imports
from logger import signals_log

def _count(tickers: list) -> str:
    """Return "1 ticker" or "N tickers" """
    return f"{len(tickers)} ticker" if len(tickers) == 1 else f"{len(tickers)} tickers"

class ErrorWatch:
    """The (strategy, ticker) pairs failing now; the cycle keeps one in CycleState, empty after a restart"""

    def __init__(self):
        self.failing = set()

    def update(self, strategy: str, tickers: set, failed: dict, clean: set) -> list:
        """Record one strategy's run this cycle and return the messages to alert

        Called only for a strategy that ran this cycle, so one that wasn't due keeps its failures open. A failing
        ticker no longer in tickers is closed with a log line and no alert; it alerts again if it returns failing.

        Parameters:
            strategy (str): The strategy's name
            tickers (set): Its tickers this cycle (watchlist plus its open positions)
            failed (dict): {ticker: "ErrorType: text"} for each ticker that raised
            clean (set): Tickers that ran without an error

        Returns:
            A list of 0 to 2 messages: newly failing tickers, then recovered ones
        """
        gone = sorted(ticker for name, ticker in self.failing if name == strategy and ticker not in tickers)
        if gone:
            self.failing.difference_update((strategy, ticker) for ticker in gone)
            signals_log.info(f"{strategy} no longer watches {', '.join(gone)}; their failures are closed")

        new = sorted(ticker for ticker in failed if (strategy, ticker) not in self.failing)
        recovered = sorted(ticker for ticker in clean if (strategy, ticker) in self.failing)
        self.failing.update((strategy, ticker) for ticker in new)
        self.failing.difference_update((strategy, ticker) for ticker in recovered)
        messages = []
        if new:
            listed = ", ".join(f"{ticker} ({failed[ticker]})" for ticker in new)
            messages.append(f"{strategy} failed on {_count(new)}: {listed}. Its other tickers still run.")
        if recovered:
            messages.append(f"{strategy} recovered on {_count(recovered)}: {', '.join(recovered)}.")
        return messages

    def forget_others(self, active: set):
        """Close, with a log line and no alert, the failures of every strategy not in active (switched off or no
        longer loaded), so each alerts again if that strategy returns failing"""
        gone = {(name, ticker) for name, ticker in self.failing if name not in active}
        if gone:
            self.failing -= gone
            signals_log.info(f"Failures closed for strategies no longer running: {sorted(gone)}")
