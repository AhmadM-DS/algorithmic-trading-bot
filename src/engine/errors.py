"""
errors.py
Remember what is failing on which ticker, so the cycle alerts once when it starts and once when it ends
"""

#Local Imports
from engine.keys import StrategyKey, TimeFrameKey
from logger import signals_log, trades_log

def _count(tickers: list) -> str:
    """Return "1 ticker" or "N tickers" """
    return f"{len(tickers)} ticker" if len(tickers) == 1 else f"{len(tickers)} tickers"

def held_note(tickers) -> str:
    """Return what a failure on held tickers means for them (6.5c D10), or "" when none is held

    Parameters:
        tickers (Iterable): The held tickers the failure involves

    Returns:
        The sentence to add to the alert, or ""
    """
    held = sorted(tickers)
    if not held:
        return ""
    it, its = ("it", "its") if len(held) == 1 else ("them", "their")
    return (f"Held: {', '.join(held)}. No sell signal for {it} until this works; {its} stop and target still work, "
            "and day positions still close at the end of the day.")

def with_held_note(message: str, held) -> str:
    """Return message with the held tickers' note added, if any (6.5c D10)

    Parameters:
        message (str): The failure's alert
        held (Iterable): The held tickers the failure involves

    Returns:
        The message, ending with held_note's sentence when any ticker is held
    """
    note = held_note(held)
    return f"{message} {note}" if note else message

class Failures:
    """The keys failing now, empty after a restart; each watch adds its own messages"""

    def __init__(self):
        self.failing = set()
        self.urgent = set()
        """The groups of failures whose alerts went to critical, kept by the caller (engine.strategies)"""

    def change(self, failed, clean) -> tuple:
        """Record what failed and what ran cleanly

        Parameters:
            failed (Iterable): Keys that failed
            clean (Iterable): Keys that were tried and worked

        Returns:
            (newly failing keys, recovered keys), each a list in the order given
        """
        new = [key for key in failed if key not in self.failing]
        recovered = [key for key in clean if key in self.failing]
        self.failing.update(new)
        self.failing.difference_update(recovered)
        return new, recovered

    def close(self, gone):
        """Close, with a log line and no alert, the failures no longer looked at, so each alerts again if it returns

        Parameters:
            gone (Callable): Returns True for a key to close
        """
        closed = {key for key in self.failing if gone(key)}
        if closed:
            self.failing -= closed
            signals_log.info(f"Failures closed, no longer running: {sorted(map(str, closed))}")

class StrategyFailures(Failures):
    """Failures whose keys each belong to one strategy and one ticker"""

    def keep_tickers(self, strategy: str, tickers: set):
        """Close a strategy's failures on tickers no longer on its list

        Parameters:
            strategy (str): The strategy's name
            tickers (set): Its tickers this cycle (watchlist plus its open positions)
        """
        self.close(lambda key: key.strategy == strategy and key.ticker not in tickers)

    def forget_others(self, active: set):
        """Close the failures of every strategy switched off or no longer loaded

        Parameters:
            active (set): Names of the strategies still running
        """
        self.close(lambda key: key.strategy not in active)

class ErrorWatch(StrategyFailures):
    """The strategies failing now, per ticker"""

    def update(self, strategy: str, tickers: set, failed: dict, clean: set, held=frozenset()) -> list:
        """Record one strategy's run this cycle and return the messages to alert

        Called only for a strategy that ran this cycle, so one that wasn't due keeps its failures open. A failing
        ticker no longer in tickers is closed with a log line and no alert; it alerts again if it returns failing.

        Parameters:
            strategy (str): The strategy's name
            tickers (set): Its tickers this cycle (watchlist plus its open positions)
            failed (dict): {ticker: "ErrorType: text"} for each ticker that raised
            clean (set): Tickers that ran without an error
            held (set): Tickers the strategy holds; the new failures among them are named as getting no sell signal

        Returns:
            A list of 0 to 2 messages: newly failing tickers, then recovered ones
        """
        self.keep_tickers(strategy, tickers)
        new, recovered = self.change([StrategyKey(strategy, ticker) for ticker in sorted(failed)],
                                     [StrategyKey(strategy, ticker) for ticker in sorted(clean)])
        messages = []
        if new:
            listed = ", ".join(f"{key.ticker} ({failed[key.ticker]})" for key in new)
            message = f"{strategy} failed on {_count(new)}: {listed}. Its other tickers still run."
            messages.append(with_held_note(message, held & {key.ticker for key in new}))
        if recovered:
            messages.append(f"{strategy} recovered on {_count(recovered)}: "
                            f"{', '.join(key.ticker for key in recovered)}.")
        return messages

class DataCheckWatch(Failures):
    """The data checks failing now, per time frame and ticker"""

    def update(self, time_frame: str, checked: set, broken: dict, held=frozenset()) -> list:
        """Record one time frame's data checks this cycle and return the messages to alert

        A ticker that works again while others of its time frame still fail is closed silently, and so is one no
        longer checked; it alerts again if it returns failing.

        Parameters:
            time_frame (str): The time frame checked
            checked (set): The tickers checked this cycle
            broken (dict): {ticker: "ErrorType: text"} for each ticker whose check raised
            held (set): Tickers its strategies hold; the new failures among them are named as getting no sell signal

        Returns:
            A list of 0 or 1 messages: newly failing tickers, or that every check works again
        """
        self.close(lambda key: key.time_frame == time_frame and key.ticker not in checked)
        failed = [TimeFrameKey("data_check", time_frame, ticker) for ticker in sorted(broken)]
        working = [key for key in self.failing if key.time_frame == time_frame and key not in failed]
        new, recovered = self.change(failed, working)
        if new:
            listed = ", ".join(f"{key.ticker} ({broken[key.ticker]})" for key in new)
            return [with_held_note(f"{time_frame} data checks failed on {_count(new)}: {listed}. Those tickers are "
                               "skipped; the others still run.", held & {key.ticker for key in new})]
        return [f"{time_frame} data checks work again."] if recovered and not broken else []

    def keep_time_frames(self, time_frames: set):
        """Close the failures of time frames no strategy uses any more

        Parameters:
            time_frames (set): The time frames still in use
        """
        self.close(lambda key: key.time_frame not in time_frames)

class ShareCountWatch:
    """Where the cycle's share count came from, so each change is alerted once (6.5c D8): sells counted from the risk
    snapshot's count go to health, no count at all (no sell can go out) to critical; when Alpaca answers again, every
    channel that alerted gets its recovery. Empty after a restart."""

    BACK = "Alpaca's share counts are back; sells are counted from them again."

    def __init__(self):
        self.open = set()
        """The failures alerted and not recovered: "snapshot" (health), "none" (critical)"""

    def failing(self) -> bool:
        """Return True while a count failure is open, so the cycle can check Alpaca again without a sell"""
        return bool(self.open)

    def update(self, source: str | None, problem: str | None) -> list:
        """Record one cycle's count and return what to alert

        Parameters:
            source (str | None): ShareBook.source: "alpaca", "snapshot", "none", or None when no count was read
                (which keeps the failures as they were)
            problem (str | None): Why Alpaca's count wasn't used

        Returns:
            [(urgent, message)]: urgent is True for critical, False for health; empty when nothing changed
        """
        if source is None:
            return []
        if source == "alpaca":
            messages = [(kind == "none", self.BACK) for kind in ("snapshot", "none") if kind in self.open]
            if messages:
                trades_log.info(self.BACK)
            self.open.clear()
            return messages
        messages = []
        if source == "snapshot" and "none" in self.open:
            self.open.discard("none")
            messages.append((True, "Sells go out again, counted from the risk snapshot's share count; Alpaca still "
                                   "doesn't give counts."))
        if source not in self.open:
            self.open.add(source)
            if source == "snapshot":
                messages.append((False, f"Alpaca didn't give share counts ({problem}); sells are counted from the risk "
                                        "snapshot's, read earlier this cycle, until it does."))
            else:
                messages.append((True, f"No share counts this cycle ({problem}). No sell goes out until Alpaca "
                                       "answers; the bot retries every cycle."))
        for _, message in messages:
            trades_log.warning(message)
        return messages
