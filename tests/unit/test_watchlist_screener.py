"""
test_watchlist_screener.py
Unit tests for watchlist.screen: FMP's gainers filtered on price, change, relative volume and float; an outage raises,
one bad candidate is skipped and counted, and a slow screen stops at its time limit (6.6 D3); relative volume
compares today's volume with the same time of day on earlier days (BUG-11)
"""

#Standard Library
from datetime import date, datetime, timedelta

#Third Party Libraries
import pandas as pd
import pytest
import requests

#Local Imports
from watchlist import ScreenerUnavailable, screen
from watchlist import screener as screener_module

FILTERS = {"price_min": 2, "price_max": 20, "change_min": 10, "relative_volume_min": 5,
           "float_min": 1_000_000, "float_max": 10_000_000}

def gainer(symbol, price=5.0, change=20.0):
    """One entry of FMP's biggest-gainers answer"""
    return {"symbol": symbol, "price": price, "changesPercentage": change}

class FakeClock:
    """A steady clock that moves only when told; sleeping moves it too"""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

class Lookups:
    """Stands in for FMP and yfinance: gainers, relative volumes and floats by symbol; a value that's an exception
    is raised; each lookup moves the clock on by its seconds"""

    def __init__(self, gainers, volumes=None, floats=None, clock=None, seconds=(0, 0, 0)):
        self.answer = gainers
        self.volumes = volumes or {}
        self.floats = floats or {}
        self.clock = clock or FakeClock()
        self.gainers_seconds, self.volume_seconds, self.float_seconds = seconds
        self.asked = []
        self.floats_asked = []
        self.limits = []

    def gainers(self, max_seconds):
        self.limits.append(max_seconds)
        self.clock.sleep(self.gainers_seconds)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def relative_volume(self, symbol):
        self.asked.append(symbol)
        self.clock.sleep(self.volume_seconds)
        return self._read(self.volumes, symbol, 10.0)

    def float_shares(self, symbol):
        self.floats_asked.append(symbol)
        self.clock.sleep(self.float_seconds)
        return self._read(self.floats, symbol, 5_000_000)

    @staticmethod
    def _read(values, symbol, default):
        value = values.get(symbol, default)
        if isinstance(value, Exception):
            raise value
        return value

def run(lookups, max_seconds=30):
    """Screen with the fake lookups and their clock"""
    return screen(FILTERS, max_seconds, gainers=lookups.gainers, relative_volume=lookups.relative_volume,
                  float_shares=lookups.float_shares, clock=lookups.clock)

def test_hits_pass_every_filter_in_fmps_order():
    """Keep the gainers inside every filter, in the order FMP gave them"""
    lookups = Lookups([gainer("BBB"), gainer("CHEAP", price=1), gainer("SLOW", change=5), gainer("AAA"),
                       gainer("QUIET"), gainer("HUGE")],
                      volumes={"QUIET": 2.0}, floats={"HUGE": 50_000_000})

    assert run(lookups).hits == ("BBB", "AAA")

def test_fmp_outage_raises():
    """Raise ScreenerUnavailable when FMP doesn't answer, so the run is retried instead of looking like a quiet day"""
    lookups = Lookups(ScreenerUnavailable("FMP didn't answer"))

    with pytest.raises(ScreenerUnavailable, match="FMP didn't answer"):
        run(lookups)

def test_no_gainers_is_an_empty_screen():
    """Return no hits, without raising, when FMP answers with an empty list"""
    assert run(Lookups([])).hits == ()

def test_bad_entry_is_skipped_and_the_rest_go_on():
    """Skip and count an entry with a bad price or symbol, or a symbol too long for the ticker column"""
    lookups = Lookups([gainer("AAA", price="n/a"), {"price": 5}, gainer("TOOLONGSYMBOL"), "junk",
                       gainer("NAN", price=float("nan")), gainer("BOOL", change=True), gainer(""), gainer(5),
                       gainer("BBB")])

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("BBB",), {"unreadable": 8})

def test_yfinance_error_skips_that_candidate_only():
    """Skip and count a candidate whose yfinance read raised, and keep screening the others"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")],
                      volumes={"AAA": ConnectionError("down")}, floats={"BBB": ValueError("bad")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("CCC",), {"yfinance": 2})

def test_yfinance_failing_for_every_candidate_raises():
    """Raise ScreenerUnavailable when every candidate's yfinance read failed: an outage, not a quiet day"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")],
                      volumes={"AAA": ConnectionError("down"), "BBB": ConnectionError("down")})

    with pytest.raises(ScreenerUnavailable, match="yfinance"):
        run(lookups)

def test_every_entry_unreadable_raises():
    """Raise ScreenerUnavailable when FMP answered but no entry could be read: its format changed, not a quiet day"""
    lookups = Lookups([gainer("AAA", price="n/a"), "junk"])

    with pytest.raises(ScreenerUnavailable, match="unreadable"):
        run(lookups)

def test_a_lone_failed_candidate_is_skipped_not_an_outage():
    """Skip a single candidate whose yfinance read failed (a new listing), without calling it an outage"""
    lookups = Lookups([gainer("NEW")], volumes={"NEW": ConnectionError("down")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == ((), {"yfinance": 1})

def test_an_empty_yfinance_answer_counts_as_yfinance():
    """Count a candidate yfinance answered empty for under yfinance, not as a bug"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], volumes={"AAA": screener_module.YFinanceEmpty("no history")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("BBB",), {"yfinance": 1})

def test_screen_counts_the_candidates_it_checked():
    """Count every candidate whose lookups ran, failed ones included, but not the ones filtered on price"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CHEAP", price=1)], volumes={"AAA": ConnectionError("x")})

    assert run(lookups).checked == 2

def test_an_unexpected_error_is_skipped_under_its_own_cause():
    """Skip a candidate whose read raised an error no lookup should raise (a bug), counted apart from yfinance"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], volumes={"AAA": RuntimeError("bug")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("BBB",), {"error": 1})

def test_a_gainer_listed_twice_is_checked_once():
    """Check and keep a symbol FMP lists twice only once"""
    lookups = Lookups([gainer("AAA"), gainer("AAA")])

    screened = run(lookups)

    assert (screened.hits, lookups.asked) == (("AAA",), ["AAA"])

@pytest.mark.parametrize("entry, volume, shares, kept", [
    (gainer("AAA", price=2), 10.0, 5_000_000, True),
    (gainer("AAA", price=20), 10.0, 5_000_000, True),
    (gainer("AAA", change=10), 10.0, 5_000_000, False),
    (gainer("AAA"), 5.0, 5_000_000, False),
    (gainer("AAA"), 10.0, 1_000_000, True),
    (gainer("AAA"), 10.0, 10_000_000, True),
])
def test_filters_at_their_edges(entry, volume, shares, kept):
    """Keep a price or float equal to its bounds; reject a change or relative volume equal to its minimum"""
    lookups = Lookups([entry], volumes={"AAA": volume}, floats={"AAA": shares})

    assert (run(lookups).hits == ("AAA",)) is kept

def test_missing_history_or_float_is_filtered_not_failed():
    """Leave out a candidate with too little history or no float, without counting it as a failure"""
    lookups = Lookups([gainer("NEW"), gainer("NOFLOAT")], volumes={"NEW": None}, floats={"NOFLOAT": None})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == ((), {})

def test_screen_stops_at_its_time_limit():
    """Start no candidate once max_seconds have passed; the rest are skipped and counted"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")], seconds=(0, 16, 16))

    screened = run(lookups, max_seconds=30)

    assert (screened.hits, screened.skipped, lookups.asked) == (("AAA",), {"out_of_time": 2}, ["AAA"])

def test_time_limit_is_checked_again_before_the_float_lookup():
    """Skip the float lookup (it has no timeout of its own) once the volume lookup used up the time"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")], seconds=(0, 16, 0))

    screened = run(lookups, max_seconds=30)

    assert (screened.hits, screened.skipped, screened.checked, lookups.floats_asked) == (
        ("AAA",), {"out_of_time": 2}, 1, ["AAA"])

def test_screen_out_of_time_before_checking_any_candidate_raises():
    """Raise ScreenerUnavailable when FMP's answer used up the time limit: a run that checked nothing isn't done"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], seconds=(31, 0, 0))

    with pytest.raises(ScreenerUnavailable, match="time limit"):
        run(lookups, max_seconds=30)

def test_screen_gives_fmp_its_time_limit():
    """Pass the screen's time limit to the FMP lookup, so its retries stop inside it"""
    lookups = Lookups([])

    run(lookups, max_seconds=30)

    assert lookups.limits == [30]

class TimedOutGet:
    """Stands in for requests.get: keeps each call's timeout and times out, moving a fake clock on by it"""

    def __init__(self, clock):
        self.clock = clock
        self.timeouts = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.timeouts.append(timeout)
        self.clock.now += timeout
        raise requests.exceptions.Timeout("slow")

class FmpAnswer:
    """Stands in for one FMP response: a status and a JSON body, or JSON that can't be read"""

    def __init__(self, status=200, body=None, bad_json=False):
        self.status_code, self.body, self.bad_json, self.text = status, body, bad_json, ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code), response=self)

    def json(self):
        if self.bad_json:
            raise requests.exceptions.JSONDecodeError("bad", "doc", 0)
        return self.body

class QueuedGet:
    """Stands in for requests.get: gives the queued answers in order and counts the calls"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    def __call__(self, url, params=None, headers=None, timeout=None):
        self.calls += 1
        return self.answers.pop(0)

def fmp(monkeypatch, use_secrets, get, clock):
    """Point the screener's FMP calls at get, with a fake key and a sleep that moves clock"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})
    monkeypatch.setattr(screener_module.requests, "get", get)
    monkeypatch.setattr(screener_module.time, "sleep", clock.sleep)

def test_fmp_refusing_the_key_isnt_retried(monkeypatch, use_secrets):
    """Give up after one try when FMP answers 401: retrying won't fix a bad key"""
    get, clock = QueuedGet(FmpAnswer(401)), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert get.calls == 1

def test_fmp_rate_limit_is_retried_until_it_answers(monkeypatch, use_secrets):
    """Try again after a 429 and return the gainers FMP then gives"""
    get, clock = QueuedGet(FmpAnswer(429), FmpAnswer(200, [gainer("AAA")])), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    gainers = screener_module.get_gainers(30, clock=clock)

    assert (gainers, get.calls) == ([gainer("AAA")], 2)

def test_fmp_answer_that_isnt_json_isnt_retried(monkeypatch, use_secrets):
    """Give up after one try when FMP's answer isn't JSON"""
    get, clock = QueuedGet(FmpAnswer(200, bad_json=True)), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert get.calls == 1

def test_fmp_retries_stop_at_the_time_limit(monkeypatch, use_secrets):
    """Shorten FMP's last try to the time left and never wait past the limit: 10 s, wait 2, 10 s, wait 4, 4 s"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})
    clock = FakeClock()
    get = TimedOutGet(clock)
    monkeypatch.setattr(screener_module.requests, "get", get)
    monkeypatch.setattr(screener_module.time, "sleep", clock.sleep)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert (get.timeouts, clock.now) == ([10, 10, 4], 30)

def test_fmp_isnt_retried_when_the_wait_would_pass_the_limit(monkeypatch, use_secrets):
    """Stop after a try when the backoff wait wouldn't leave any time for another"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})
    clock = FakeClock()
    get = TimedOutGet(clock)
    monkeypatch.setattr(screener_module.requests, "get", get)
    monkeypatch.setattr(screener_module.time, "sleep", clock.sleep)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(11, clock=clock)

    assert get.timeouts == [10]

def test_fmp_failure_in_the_request_raises(monkeypatch):
    """Raise ScreenerUnavailable when FMP's request fails, instead of an empty list"""
    monkeypatch.setattr(screener_module, "_get", lambda endpoint, max_seconds, clock: None)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30)

def test_fmp_answer_that_isnt_a_list_raises(monkeypatch):
    """Raise ScreenerUnavailable when FMP answers with something other than a list"""
    monkeypatch.setattr(screener_module, "_get", lambda endpoint, max_seconds, clock: {"Error Message": "limit"})

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30)

def test_empty_yfinance_history_is_a_failed_read(monkeypatch):
    """Raise when yfinance gives back no history at all: it swallows its own errors and answers empty"""
    monkeypatch.setattr(screener_module.yf, "download", lambda *args, **kwargs: pd.DataFrame())

    with pytest.raises(screener_module.YFinanceEmpty, match="AAA"):
        screener_module.get_relative_volume("AAA")

TODAY = date(2026, 12, 8)

def bars(days, times, volume=100, today_volume=None):
    """5-minute bars in New York time: `days` trading days before TODAY and TODAY, each at `times` (HH:MM); today's
    bars have today_volume when given"""
    stamps, volumes = [], []
    for back in range(days, -1, -1):
        day = TODAY - timedelta(days=back)
        for clock_time in times:
            stamps.append(datetime.combine(day, datetime.strptime(clock_time, "%H:%M").time()))
            volumes.append(volume if back or today_volume is None else today_volume)
    index = pd.DatetimeIndex(stamps).tz_localize("America/New_York")
    return pd.DataFrame({"Volume": volumes}, index=index)

def without(history, day, clock_time):
    """The bars without the one on `day` at `clock_time` (HH:MM)"""
    return history[~((history.index.date == day) & (history.index.strftime("%H:%M") == clock_time))]

def test_relative_volume_compares_the_same_time_of_day():
    """Compare today's volume so far with earlier days' volume up to the same time, not their whole day"""
    history = bars(10, ["09:00", "09:30", "09:35", "15:00"], today_volume=500)
    history = without(history, TODAY, "15:00")

    ratio = screener_module.relative_volume_from(history, TODAY, lookback_days=10)

    assert ratio == pytest.approx(5.0)

def test_todays_last_bar_is_left_out_while_it_fills():
    """Leave out today's last bar (still filling) and the same slot on earlier days"""
    history = bars(10, ["09:00", "09:05"], today_volume=500)
    history.iloc[-1, 0] = 1

    ratio = screener_module.relative_volume_from(history, TODAY, lookback_days=10)

    assert ratio == pytest.approx(5.0)

def test_a_day_with_no_bars_by_that_time_counts_as_zero():
    """Count an earlier day with no trades by that time as zero volume, not leave it out"""
    history = bars(10, ["09:00", "09:05"], volume=100, today_volume=100)
    history = without(history, TODAY - timedelta(days=1), "09:00")

    ratio = screener_module.relative_volume_from(history, TODAY, lookback_days=10)

    assert ratio == pytest.approx(1 / 0.9)

@pytest.mark.parametrize("history", [
    bars(5, ["09:00", "09:05"]),
    bars(10, ["09:00", "09:05"], volume=0),
    bars(10, ["09:05"]),
    bars(10, ["09:00", "09:05"], volume=float("nan")),
], ids=["short history", "no earlier volume", "nothing closed today", "unreadable volume"])
def test_no_relative_volume_without_enough_to_compare(history):
    """Return None for too few earlier days, no earlier volume, no closed bar today or a volume that isn't a number"""
    assert screener_module.relative_volume_from(history, TODAY, lookback_days=10) is None
