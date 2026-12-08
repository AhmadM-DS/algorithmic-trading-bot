"""
test_exit_shares.py
Unit tests for ShareBook: one Alpaca share count per cycle, read once, lowered by every sell, and spent tickers
"""

#Local Imports
from execution.broker import BrokerUnavailable
from exits import ShareBook

class Positions:
    """Stands in for the broker: answers get_positions with counts, or raises error; counts every call"""

    def __init__(self, counts=None, error=None):
        self.counts, self.error, self.calls = counts or {}, error, 0

    def get_positions(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return dict(self.counts)

DOWN = BrokerUnavailable("No answer from Alpaca: read timed out")

def test_alpaca_is_asked_once_and_only_when_a_count_is_needed():
    """Read the counts lazily, once per cycle, however many tickers ask"""
    broker = Positions({"AAPL": 10})
    book = ShareBook(broker)
    asked_before = broker.calls

    counts = (book.available("AAPL"), book.available("MSFT"), book.available("AAPL"))

    assert (asked_before, counts, broker.calls) == (0, (10, 0, 10), 1)

def test_each_sell_lowers_the_count_for_the_next():
    """Lower the count by every sell sent, since Alpaca's doesn't drop until the sell fills"""
    book = ShareBook(Positions({"AAPL": 15}))

    book.sold("AAPL", 10)

    assert book.available("AAPL") == 5

def test_no_answer_from_alpaca_uses_the_fallback_count():
    """Use the count read earlier this cycle (the snapshot's) when Alpaca can't answer now, and ask only once"""
    broker = Positions(error=DOWN)
    book = ShareBook(broker, fallback={"AAPL": 7})

    counts = (book.available("AAPL"), book.available("AAPL"))

    assert (counts, broker.calls) == ((7, 7), 1)

def test_no_answer_and_no_fallback_leaves_no_count():
    """Say why no count can be sold from when Alpaca can't answer and nothing was read earlier"""
    book = ShareBook(Positions(error=DOWN))

    assert (book.available("AAPL"), book.unusable("AAPL")) == (None, "broker_unavailable")

def test_ticker_whose_sell_was_never_confirmed_is_spent():
    """Treat a ticker whose sell went out but was never counted as spent: its count is unknown, not zero"""
    broker = Positions({"AAPL": 10, "MSFT": 4})
    book = ShareBook(broker)

    book.sending("AAPL")

    assert (book.unusable("AAPL"), book.available("AAPL"), book.available("MSFT")) == ("spent", None, 4)

def test_confirmed_sell_lowers_the_count_and_keeps_the_ticker_usable():
    """Count a sell once it's confirmed sent (or 0 when Alpaca refused it), and keep selling the ticker"""
    book = ShareBook(Positions({"AAPL": 15}))

    book.sending("AAPL")
    book.sold("AAPL", 10)
    book.sending("AAPL")
    book.sold("AAPL", 0)

    assert (book.unusable("AAPL"), book.available("AAPL")) == (None, 5)

def test_answer_alpaca_sends_that_cannot_be_read_uses_the_fallback_once():
    """Treat an unreadable positions answer like no answer: the fallback count, asked once, the reason logged"""
    broker = Positions(error=TypeError("qty is None"))
    book = ShareBook(broker, fallback={"AAPL": 7})

    counts = (book.available("AAPL"), book.available("AAPL"))

    assert (counts, broker.calls) == ((7, 7), 1)

def test_answer_that_cannot_be_read_and_no_fallback_leaves_no_count():
    """Say there's no count when Alpaca's answer can't be read and nothing was read earlier"""
    book = ShareBook(Positions(error=TypeError("qty is None")))

    assert book.unusable("AAPL") == "broker_unavailable"

def test_fallback_is_copied_so_selling_never_changes_the_snapshot():
    """Lower a copy of the fallback, so the snapshot it came from keeps its counts"""
    snapshot = {"AAPL": 7}
    book = ShareBook(Positions(error=DOWN), fallback=snapshot)

    book.sold("AAPL", 7)

    assert (book.available("AAPL"), snapshot) == (0, {"AAPL": 7})

def test_source_is_none_until_a_count_is_needed():
    """Say nothing about the count's source before any sell asked for it"""
    book = ShareBook(Positions({"AAPL": 10}), fallback={"AAPL": 7})

    assert book.source is None

def test_source_names_where_the_count_came_from():
    """Name the count's source: Alpaca, the snapshot's fallback, or none, with Alpaca's problem kept for the alert"""
    books = [ShareBook(Positions({"AAPL": 10})), ShareBook(Positions(error=DOWN), fallback={"AAPL": 7}),
             ShareBook(Positions(error=DOWN))]

    for book in books:
        book.available("AAPL")

    assert [book.source for book in books] == ["alpaca", "snapshot", "none"]
    assert [book.problem for book in books] == [None, f"BrokerUnavailable: {DOWN}", f"BrokerUnavailable: {DOWN}"]

def test_positions_answer_missing_a_field_falls_back_like_an_unreadable_one():
    """Treat a KeyError from reading Alpaca's positions like any unreadable answer: the fallback count"""
    book = ShareBook(Positions(error=KeyError("qty")), fallback={"AAPL": 7})

    assert (book.available("AAPL"), book.source) == (7, "snapshot")

def test_unexpected_error_reading_alpaca_still_names_no_count():
    """Name the source "none" when reading Alpaca's positions hits a bug, so the missing count is still alerted"""
    book = ShareBook(Positions(error=RuntimeError("boom")), fallback={"AAPL": 7})

    try:
        book.available("AAPL")
    except RuntimeError:
        pass

    assert (book.source, book.problem, book.unusable("AAPL")) == ("none", "RuntimeError: boom", "broker_unavailable")

def test_check_reads_alpaca_once_without_a_sell():
    """Read Alpaca's counts when asked to check, even with no sell, and only once per cycle"""
    broker = Positions({"AAPL": 10})
    book = ShareBook(broker)

    sources = (book.check(), book.check())

    assert (sources, broker.calls) == (("alpaca", "alpaca"), 1)
