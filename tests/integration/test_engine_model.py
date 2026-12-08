"""
test_engine_model.py
Integration tests for the entry slot in the cycle: only buys are scored, after the sells went out; what each signal
is saved with; and that a failing entry model passes every buy with one alert when it breaks and one when it's back
"""

#Local Imports
from cycle_samples import (PREVIOUS_CLOSE, CycleConnection, Notes, held_by_seller, inputs, priced, saved_signals,
                           seen_before)
from engine import run_cycle
from engine_samples import Buyer, Seller, TradingBroker
from risk_samples import add_strategy

class Model:
    """A test entry model: answers (passed, probability) per ticker (or for all), or raises its error; records each
    ticker it was asked about and, when given a broker, the sells already sent at that moment"""
    NAME = "test_model"
    VERSION = "2.1.0"

    def __init__(self, answer=(False, 0.25), error: Exception | None = None, broker=None):
        self.answer, self.error, self.broker = answer, error, broker
        self.asked, self.sells_seen = [], []

    def predict(self, signal, features):
        self.asked.append((signal.side, signal.ticker))
        if self.broker is not None:
            self.sells_seen.append(list(self.broker.sells()))
        if self.error is not None:
            raise self.error
        return self.answer.get(signal.ticker, (True, 0.5)) if isinstance(self.answer, dict) else self.answer

def model_columns(conn) -> list:
    """(side, ticker, model_version, probability) of every saved signal, in the order saved"""
    rows = conn.execute("SELECT s.side, t.ticker, s.model_version, s.probability FROM signals s "
                        "JOIN tickers t ON t.ticker_id = s.ticker_id ORDER BY s.signal_id").fetchall()
    return [(row.side, row.ticker, row.model_version, None if row.probability is None else float(row.probability))
            for row in rows]

def buy_cycle(conn, model=None, notes=None, state=None, tickers=("AAPL",)) -> TradingBroker:
    """Run one cycle of a live buyer on tickers with model in the entry slot and return its broker"""
    broker = TradingBroker()
    run_cycle(inputs(CycleConnection(conn), {"buyer": Buyer()}, data_client=priced(*tickers), broker=broker,
                     entry_model=model, notes=notes, watchlist=tickers), state or seen_before())
    return broker

def test_empty_slot_saves_pass_all_and_the_buy_goes_out(bot_conn):
    """Prove with pass_all every buy passes, is sent, and is saved with who decided and no probability"""
    add_strategy(bot_conn, name="buyer", mode="live")

    broker = buy_cycle(bot_conn)

    assert model_columns(bot_conn) == [("buy", "AAPL", "pass_all 1.0.0", None)]
    assert len(broker.buys()) == 1

def test_buy_the_entry_model_rejects_is_skipped_and_not_sent_but_keeps_its_risk_decision(bot_conn):
    """Prove a rejected buy is saved skipped ("entry_model") with its probability and risk decision, and no order
    goes out"""
    add_strategy(bot_conn, name="buyer", mode="live")

    broker = buy_cycle(bot_conn, model=Model())

    [(strategy, side, ticker, taken, quantity, code, decisions, reviews)] = saved_signals(bot_conn)
    assert (side, taken, quantity, code, decisions) == ("buy", False, 0, "entry_model", 1)
    assert model_columns(bot_conn) == [("buy", "AAPL", "test_model 2.1.0", 0.25)]
    assert broker.buys() == []

def test_rejected_buy_doesnt_stop_the_next_buy(bot_conn):
    """Prove a buy the entry model rejects leaves the next buy of the cycle to be sent"""
    add_strategy(bot_conn, name="buyer", mode="live")

    broker = buy_cycle(bot_conn, model=Model(answer={"AAPL": (False, 0.1)}), tickers=("AAPL", "MSFT"))

    assert [buy[0] for buy in broker.buys()] == ["MSFT"]

def test_shadow_buy_the_entry_model_rejects_stays_shadow_first(bot_conn):
    """Prove a shadow buy the entry model rejects keeps shadow as its primary reason, so the labeler still judges it"""
    add_strategy(bot_conn, name="buyer", mode="shadow")

    buy_cycle(bot_conn, model=Model())

    codes = bot_conn.execute("SELECT r.code FROM signal_skip_reasons x JOIN skip_reasons r "
                             "ON r.skip_reason_id = x.skip_reason_id ORDER BY r.[priority]").fetchall()
    assert saved_signals(bot_conn)[0][5] == "shadow"
    assert [row.code for row in codes] == ["shadow", "entry_model"]

def test_sell_is_never_asked_and_goes_out_before_any_buy_is_scored(bot_conn):
    """Prove the entry model is asked about buys only, after the cycle's sells were sent, so a slow model can't
    delay a sell; the sell is saved with no model_version or probability"""
    sample = held_by_seller(bot_conn)
    add_strategy(bot_conn, name="buyer", mode="live")
    broker = TradingBroker(sample["orders"], positions={"AAPL": 10})
    model = Model(answer=(False, 0.25), broker=broker)

    run_cycle(inputs(CycleConnection(bot_conn), {"seller": Seller(), "buyer": Buyer()},
                     data_client=priced("AAPL", "MSFT"), broker=broker, entry_model=model,
                     watchlist=("AAPL", "MSFT")), seen_before())

    assert {side for side, _ in model.asked} == {"buy"}
    assert all(seen == [("AAPL", 10)] for seen in model.sells_seen) and model.sells_seen
    assert broker.sells() == [("AAPL", 10)]
    assert [row for row in model_columns(bot_conn) if row[0] == "sell"] == [("sell", "AAPL", None, None)]

def entry_alerts(notes: Notes) -> list:
    """The health messages about the entry slot (it only drops buys, 6.5b D3)"""
    return [message for kind, message in notes.sent if kind == "health" and "entry model" in message.lower()]

def test_failing_entry_model_passes_the_buy_and_alerts_once_until_it_works(bot_conn):
    """Prove a crashing entry model lets the buy through with no model_version, alerts once while it keeps failing,
    and once when it works again"""
    add_strategy(bot_conn, name="buyer", mode="live")
    notes, state = Notes(), seen_before()
    broken = Model(error=RuntimeError("model file missing"))

    first = buy_cycle(bot_conn, model=broken, notes=notes, state=state)
    state.last_candle["buyer"] = PREVIOUS_CLOSE
    buy_cycle(bot_conn, model=broken, notes=notes, state=state)
    failing = entry_alerts(notes)
    state.last_candle["buyer"] = PREVIOUS_CLOSE
    buy_cycle(bot_conn, model=Model(answer=(True, 0.9)), notes=notes, state=state)

    assert len(first.buys()) == 1
    assert model_columns(bot_conn)[0] == ("buy", "AAPL", None, None)
    assert len(failing) == 1 and "model file missing" in failing[0]
    assert len(entry_alerts(notes)) == 2 and "works again" in entry_alerts(notes)[1]

def test_cycle_that_scores_no_buy_never_says_the_entry_model_works_again(bot_conn):
    """Prove a failing entry model stays failing through a cycle with no buy to score (no false recovery)"""
    add_strategy(bot_conn, name="buyer", mode="live")
    notes, state = Notes(), seen_before()

    buy_cycle(bot_conn, model=Model(error=RuntimeError("model file missing")), notes=notes, state=state)
    run_cycle(inputs(CycleConnection(bot_conn), {}, broker=TradingBroker(), entry_model=Model(answer=(True, 0.9)),
                     notes=notes), state)

    assert len(entry_alerts(notes)) == 1

def test_entry_model_skip_is_saved_beside_a_risk_skip_in_priority_order(bot_conn):
    """Prove a buy that both risk and the entry model reject keeps every reason, in SKIP_PRIORITY order, with its
    risk decision"""
    add_strategy(bot_conn, name="buyer", budget=0, mode="live")

    buy_cycle(bot_conn, model=Model())

    codes = [row.code for row in bot_conn.execute(
        "SELECT r.code FROM signal_skip_reasons x JOIN skip_reasons r ON r.skip_reason_id = x.skip_reason_id "
        "ORDER BY r.[priority]").fetchall()]
    [(strategy, side, ticker, taken, quantity, code, decisions, reviews)] = saved_signals(bot_conn)
    assert codes[0] == "entry_model" and len(codes) >= 2
    assert (code, decisions) == ("entry_model", 1)
