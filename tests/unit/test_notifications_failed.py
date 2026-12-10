"""
test_notifications_failed.py
Unit tests for D6: the failed-message log, the resend every minute and the end-of-day summary, with a fake Discord
"""

#Standard Library
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import threading
import time

#Third Party Libraries
import pytest

#Local Imports
import notifications
from config.constants import DISCORD_MAX_MESSAGE_CHARS, DISCORD_MENTION, NOTIFY_RETRY_BATCH
from notifications.failed import FailedLog
from notifications.sender import PART_LIMIT, Notifier

CRITICAL = "100000000000000001"
HEALTH = "100000000000000002"
ROUTINE = "100000000000000003"
ROUTES = {"paper": {"critical": CRITICAL, "health": HEALTH, "routine": ROUTINE, "audit": None}}

FAILED_AT = datetime(2026, 11, 27, 15, 32, tzinfo=timezone.utc)
"""10:32 in New York"""

class FakeResponse:
    """Just enough of a requests.Response: a status and a JSON body"""
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.body = body

    def json(self):
        return self.body

class FakeDiscord:
    """Answer 503 while down, 200 otherwise, and record every call"""
    def __init__(self, down=False):
        self.down = down
        self.calls = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "content": json["content"]})
        return FakeResponse(503 if self.down else 200)

    def contents(self):
        return [call["content"] for call in self.calls]

    def channels(self):
        return [call["url"].split("/channels/")[1].split("/")[0] for call in self.calls]

class FakeClock:
    """A UTC clock the test sets by hand"""
    def __init__(self, now=FAILED_AT):
        self.now = now

    def __call__(self):
        return self.now

@pytest.fixture
def log_path(tmp_path):
    """Where this test's failed-message log lives"""
    return tmp_path / "notifications_failed_bot.log"

def notifier(discord, log_path, clock=None, token="bot-token", routes=ROUTES):
    """Build a Notifier on the fake Discord that saves failed messages to log_path"""
    return Notifier(environment="paper", token=token, routes=routes, http_post=discord, sleep=lambda s: None,
                    failed_log=FailedLog(log_path), clock=clock or FakeClock())

def lines(log_path) -> list:
    """Return the log file's lines as parsed JSON"""
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]

def test_saved_part_is_one_json_line(log_path):
    """Save each part as one JSON line with an id, the UTC time, kind, asset and text"""
    failed = FailedLog(log_path)

    failed.save("trades", "day", ["Bought AAPL"], FAILED_AT)

    [line] = lines(log_path)
    assert (line["failed_at"], line["kind"], line["asset"], line["message"]) == \
           ("2026-11-27T15:32:00+00:00", "trades", "day", "Bought AAPL")
    assert line["id"]

def test_sent_line_marks_a_part_done_without_rewriting(log_path):
    """Mark a resent part with a new sent line; the failed line stays"""
    failed = FailedLog(log_path)
    failed.save("routine", None, ["one", "two"], FAILED_AT)
    first = failed.pending()[0]

    failed.mark_sent(first.id)

    assert [entry.message for entry in failed.pending()] == ["two"]
    assert len(lines(log_path)) == 3

def test_pending_is_rebuilt_after_a_restart(log_path):
    """Read what's still waiting from the file, so a restart loses nothing"""
    FailedLog(log_path).save("critical", None, ["Kill switch on"], FAILED_AT)

    pending = FailedLog(log_path).pending()

    assert [(entry.kind, entry.message, entry.failed_at) for entry in pending] == \
           [("critical", "Kill switch on", FAILED_AT)]

def test_bad_line_is_skipped_and_logged_once(log_path, caplog):
    """Skip a line that can't be read, keep the rest, and log it once"""
    failed = FailedLog(log_path)
    failed.save("routine", None, ["before"], FAILED_AT)
    with log_path.open("a", encoding="utf-8") as file:
        file.write('{"id": "broken", "kind": \n')
        file.write('["not", "a", "record"]\n')
    failed.save("routine", None, ["after"], FAILED_AT)

    with caplog.at_level(logging.WARNING, logger="health"):
        first, second = failed.pending(), failed.pending()

    assert [entry.message for entry in first] == ["before", "after"] == [entry.message for entry in second]
    assert caplog.text.count("Unreadable line") == 2

def test_no_file_means_nothing_pending(log_path):
    """Report nothing waiting before anything failed"""

    pending = FailedLog(log_path).pending()

    assert pending == []

def test_rotate_renames_with_the_day(log_path):
    """Move the day's file aside under its New York date, leaving nothing pending"""
    failed = FailedLog(log_path)
    failed.save("routine", None, ["one"], FAILED_AT)

    rotation = failed.rotate(date(2026, 11, 27))

    assert rotation.path.name == "notifications_failed_bot.log.2026-11-27"
    assert (log_path.exists(), failed.pending()) == (False, [])

def test_second_rotate_the_same_day_keeps_the_first(log_path):
    """Never overwrite an earlier rotated file of the same day"""
    failed = FailedLog(log_path)
    failed.save("routine", None, ["one"], FAILED_AT)
    failed.rotate(date(2026, 11, 27))
    failed.save("routine", None, ["two"], FAILED_AT)

    rotation = failed.rotate(date(2026, 11, 27))

    assert rotation.path.name == "notifications_failed_bot.log.2026-11-27-2"

def test_rotate_without_a_file_does_nothing(log_path):
    """Return None when there's no file to rotate"""

    rotated = FailedLog(log_path).rotate(date(2026, 11, 27))

    assert rotated is None

def test_failed_post_saves_the_failed_part_and_the_rest(log_path):
    """Save only the parts that didn't go out, starting at the one that failed"""
    discord = FakeDiscord()
    sender = notifier(discord, log_path)
    answers = iter([FakeResponse(200), FakeResponse(503)])
    sender.http_post = lambda url, **kwargs: next(answers)
    text = "\n".join(["x" * 1500, "y" * 1500, "z" * 1500])

    sender.send("routine", text)

    assert [line["message"] for line in lines(log_path)] == ["y" * 1500, "z" * 1500]

def test_logged_only_message_is_not_saved(log_path):
    """Save nothing for a kind whose channel isn't set up: it was never meant to be posted"""
    sender = notifier(FakeDiscord(), log_path)

    sender.send("audit", "Audit passed")

    assert not log_path.exists()

def test_unknown_route_is_saved_under_health(log_path):
    """Save a misrouted message as it was sent: to health, with its marker"""
    sender = notifier(FakeDiscord(down=True), log_path)

    sender.send("critcal", "Kill switch on")

    [line] = lines(log_path)
    assert (line["kind"], line["message"]) == ("health", "[no route: critcal/None] Kill switch on")

def test_resend_marks_the_delay_and_the_line_sent(log_path):
    """Resend a failed message marked with when it first failed (New York time), then never again"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    sender.send("routine", "Market is open")
    discord.down = False

    first, second = sender.retry_failed(), sender.retry_failed()

    assert (first, second) == (1, 0)
    assert discord.contents()[-1] == "(delayed, first failed Nov 27 10:32 ET) Market is open"

def test_critical_is_resent_before_older_messages(log_path):
    """Resend critical first, then the rest oldest first"""
    discord = FakeDiscord(down=True)
    clock = FakeClock()
    sender = notifier(discord, log_path, clock=clock)
    sender.send("routine", "older routine")
    clock.now += timedelta(minutes=1)
    sender.send("health", "newer health")
    clock.now += timedelta(minutes=1)
    sender.send("critical", "newest critical")
    discord.down, discord.calls = False, []

    sender.retry_failed()

    assert discord.channels() == [CRITICAL, ROUTINE, HEALTH]

def test_resend_stops_at_the_first_failure(log_path):
    """Stop resending while Discord still refuses, and keep everything pending"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    sender.send("routine", "one")
    sender.send("routine", "two")
    discord.calls = []

    resent = sender.retry_failed()

    assert (resent, len(discord.calls), len(sender.failed_log.pending())) == (0, 1, 2)

def test_rejected_message_doesnt_block_the_rest(log_path):
    """Drop a message Discord refuses on its own (400) and resend the ones after it; only an outage stops the batch"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    sender.send("routine", "rejected one")
    sender.send("routine", "good one")
    answers = iter([FakeResponse(400), FakeResponse(200)])
    sender.http_post = lambda url, **kwargs: next(answers)

    resent = sender.retry_failed()

    assert (resent, sender.failed_log.pending()) == (1, [])
    assert [entry.message for entry in sender.failed_log.dropped()] == ["rejected one"]

def test_failed_resend_is_not_saved_again(log_path):
    """Keep one line per message: a resend that fails adds nothing"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    sender.send("routine", "one")

    sender.retry_failed()

    assert len(lines(log_path)) == 1

def test_resend_is_capped_per_call(log_path):
    """Resend at most NOTIFY_RETRY_BATCH messages per minute, so the backlog can't trip a rate limit"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    for i in range(NOTIFY_RETRY_BATCH + 3):
        sender.send("routine", f"message {i}")
    discord.down = False

    resent = sender.retry_failed()

    assert (resent, len(sender.failed_log.pending())) == (NOTIFY_RETRY_BATCH, 3)

def test_resend_after_a_restart(log_path):
    """Resend what an earlier run saved"""
    discord = FakeDiscord(down=True)
    notifier(discord, log_path).send("routine", "before restart")
    discord.down = False

    resent = notifier(discord, log_path).retry_failed()

    assert resent == 1

def test_resend_skips_a_kind_no_longer_set_up(log_path):
    """Leave a message pending when its channel isn't set up any more, and resend the others"""
    discord = FakeDiscord(down=True)
    notifier(discord, log_path).send("routine", "routine one")
    notifier(discord, log_path).send("health", "health one")
    discord.down = False
    sender = notifier(discord, log_path, routes={"paper": {"critical": CRITICAL, "health": HEALTH, "routine": None}})

    resent = sender.retry_failed()

    assert (resent, [entry.message for entry in sender.failed_log.pending()]) == (1, ["routine one"])

def test_resend_never_raises(log_path, monkeypatch):
    """Return 0 instead of raising when reading the log fails unexpectedly"""
    sender = notifier(FakeDiscord(), log_path)
    monkeypatch.setattr(sender.failed_log, "pending", lambda: 1 / 0)

    resent = sender.retry_failed()

    assert resent == 0

def test_every_saved_part_fits_with_its_marker(log_path):
    """Leave room in every part for the delay marker, so a resend is never over Discord's limit"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    sender.send("routine", "\n".join("w" * 1999 for _ in range(3)))
    discord.down, discord.calls = False, []

    sender.retry_failed()

    assert discord.calls and all(len(content) <= DISCORD_MAX_MESSAGE_CHARS for content in discord.contents())

def test_report_sends_one_summary_and_rotates(log_path):
    """Send one critical line naming how many messages are still waiting and where, then start a new file"""
    discord = FakeDiscord(down=True)
    clock = FakeClock(datetime(2026, 11, 27, 21, 30, tzinfo=timezone.utc))
    sender = notifier(discord, log_path, clock=clock)
    sender.send("routine", "one")
    sender.send("routine", "two")
    discord.down, discord.calls = False, []

    waiting = sender.report_failed()

    assert waiting == 2
    assert discord.channels() == [CRITICAL]
    assert "2 Discord messages couldn't be delivered" in discord.contents()[0]
    assert "notifications_failed_bot.log.2026-11-27" in discord.contents()[0]
    assert sender.failed_log.pending() == []

def test_report_with_nothing_waiting_sends_nothing(log_path):
    """Send no summary when every message went out, but still rotate the day's file"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    sender.send("routine", "one")
    discord.down = False
    sender.retry_failed()
    discord.calls = []

    waiting = sender.report_failed()

    assert (waiting, discord.calls, log_path.exists()) == (0, [], False)

def test_report_that_cant_be_sent_is_saved_for_resend(log_path):
    """Save the summary to the new file when the bot can't post it"""
    sender = notifier(FakeDiscord(down=True), log_path)
    sender.failed_log.save("routine", None, ["one"], FAILED_AT)

    sender.report_failed()

    assert [entry.kind for entry in sender.failed_log.pending()] == ["critical"]

def test_configure_saves_failed_messages_per_process(monkeypatch, tmp_path):
    """Save each process's failed messages in its own file in the log folder"""
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    discord = FakeDiscord(down=True)
    notifications.configure("paper", "bot-token", ROUTES, process="fill_stream", log_dir=tmp_path,
                            http_post=discord, sleep=lambda s: None)

    notifications.send("routine", "one")

    assert (tmp_path / "notifications_failed_fill_stream.log").exists()

def test_configure_reports_an_unknown_process(monkeypatch, tmp_path):
    """Report a process other than bot and fill_stream, and save no failed messages"""
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    discord = FakeDiscord(down=True)

    problems = notifications.configure("paper", "bot-token", ROUTES, process="screener", log_dir=tmp_path,
                                       http_post=discord, sleep=lambda s: None)
    notifications.send("routine", "one")

    assert len(problems) == 1
    assert list(tmp_path.iterdir()) == []

def test_configure_without_saving_failed_messages_reports_nothing(monkeypatch, tmp_path):
    """Save no failed messages and report no problem for a process that resends by checking again (the watchdog)"""
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    discord = FakeDiscord(down=True)

    problems = notifications.configure("paper", "bot-token", ROUTES, process="watchdog", save_failed=False,
                                       log_dir=tmp_path, http_post=discord, sleep=lambda s: None)
    notifications.send("routine", "one")

    assert problems == []
    assert list(tmp_path.iterdir()) == []

def test_unsent_holds_waiting_and_dropped_parts(log_path):
    """Return every part that never went out, waiting or dropped, but not the resent ones"""
    failed = FailedLog(log_path)
    failed.save("routine", None, ["sent", "dropped", "waiting"], FAILED_AT)
    sent, dropped, _ = failed.pending()
    failed.mark_sent(sent.id)
    failed.mark_dropped(dropped.id, "status 400")

    unsent = failed.unsent()

    assert [entry.message for entry in unsent] == ["dropped", "waiting"]

def test_report_counts_dropped_messages(log_path):
    """Count messages Discord refused in the end-of-day summary, with the ones still waiting"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path)
    sender.send("routine", "refused")
    sender.send("routine", "waiting")
    answers = iter([FakeResponse(400), FakeResponse(503), FakeResponse(200)])
    sender.http_post = lambda url, **kwargs: next(answers)
    sender.retry_failed()

    waiting = sender.report_failed()

    assert waiting == 2

def test_critical_refused_by_the_bot_is_saved_for_resending(log_path):
    """Save a critical alert the bot's token is refused for (401), so it goes out once the token works"""
    sender = notifier(FakeDiscord(), log_path)
    sender.http_post = lambda url, **kwargs: FakeResponse(401)

    sent = sender.send("critical", "No stop at Alpaca")

    assert (sent, [entry.kind for entry in sender.failed_log.pending()]) == (False, ["critical"])

def test_critical_saved_without_a_token_is_resent_after_a_restart_with_one(log_path):
    """Resend a critical alert saved while the bot token was missing, once a restart brings the token"""
    discord = FakeDiscord()
    notifier(discord, log_path, token=None).send("critical", "Kill switch on")
    restarted = notifier(discord, log_path)

    resent = restarted.retry_failed()

    assert (resent, discord.channels(), restarted.failed_log.pending()) == (1, [CRITICAL], [])

def test_saved_parts_wait_while_there_is_no_token(log_path):
    """Keep saved parts waiting, posting nothing, while the bot token is missing"""
    discord = FakeDiscord()
    sender = notifier(discord, log_path, token=None)
    sender.failed_log.save("critical", None, ["Kill switch on"], FAILED_AT)

    resent = sender.retry_failed()

    assert (resent, discord.calls, len(sender.failed_log.pending())) == (0, [], 1)

def test_report_with_no_way_to_post_is_logged_and_saved(log_path, caplog):
    """Log the summary as a health warning when there's no channel or token, and save it so it goes out once one is
    set"""
    sender = Notifier(environment="paper", token=None, routes=ROUTES, http_post=FakeDiscord(), sleep=lambda s: None,
                      failed_log=FailedLog(log_path), clock=FakeClock())
    sender.failed_log.save("routine", None, ["one"], FAILED_AT)

    with caplog.at_level(logging.WARNING, logger="health"):
        waiting = sender.report_failed()

    assert waiting == 1
    assert [entry.kind for entry in sender.failed_log.pending()] == ["critical"]
    assert "couldn't be delivered" in caplog.text

def test_report_carries_waiting_critical_messages_into_the_new_file(log_path):
    """Keep every critical still waiting at the report in the new file, with its first failure time, so it's resent
    after the day ends; other kinds stay in the day's file"""
    sender = notifier(FakeDiscord(), log_path, token=None)
    sender.failed_log.save("critical", None, ["Kill switch on"], FAILED_AT)
    sender.failed_log.save("routine", None, ["Market is open"], FAILED_AT)

    sender.report_failed()

    carried = [(entry.kind, entry.message, entry.failed_at) for entry in sender.failed_log.pending()
               if entry.origin == "carried"]
    assert carried == [("critical", "Kill switch on", FAILED_AT)]
    assert not any(entry.message == "Market is open" for entry in sender.failed_log.pending())

def test_critical_carried_over_the_report_is_resent_after_a_restart_with_a_token(log_path):
    """Resend a critical saved without a token on an earlier day, once a restart brings the token"""
    discord = FakeDiscord()
    first_day = notifier(discord, log_path, token=None)
    first_day.send("critical", "Kill switch on")
    first_day.report_failed()
    next_day = notifier(discord, log_path)

    next_day.retry_failed()

    assert any(content.endswith(f"Kill switch on {DISCORD_MENTION}") for content in discord.contents())

def test_resend_reads_nothing_without_a_token(log_path):
    """Leave the file unread every minute while there's no bot token, since nothing could be posted"""
    reads = []

    class CountingLog(FailedLog):
        """A FailedLog that counts pending() reads"""

        def pending(self):
            reads.append(1)
            return super().pending()

    sender = Notifier(environment="paper", token=None, routes=ROUTES, http_post=FakeDiscord(), sleep=lambda s: None,
                      failed_log=CountingLog(log_path), clock=FakeClock())
    sender.failed_log.save("critical", None, ["Kill switch on"], FAILED_AT)

    resent = sender.retry_failed()

    assert (resent, reads) == (0, [])

def test_saved_critical_its_channel_refuses_is_resent_to_health(log_path):
    """Resend a saved critical alert its channel refuses (404) to the health channel, marked, and mark it sent"""
    sender = notifier(FakeDiscord(), log_path)
    sender.failed_log.save("critical", None, ["Kill switch on"], FAILED_AT)
    calls = []

    def critical_refused(url, json=None, headers=None, timeout=None):
        calls.append((url.split("/channels/")[1].split("/")[0], json["content"]))
        return FakeResponse(404 if CRITICAL in url else 200)

    sender.http_post = critical_refused

    resent = sender.retry_failed()

    assert (resent, [channel for channel, _ in calls], sender.failed_log.pending()) == (1, [CRITICAL, HEALTH], [])
    assert calls[1][1].startswith("[critical channel refused: status 404] (delayed, first failed")

def test_critical_refused_by_both_channels_is_never_dropped(log_path):
    """Keep a critical alert waiting when the critical and health channels both refuse it (403), never drop it"""
    sender = notifier(FakeDiscord(), log_path)
    sender.failed_log.save("critical", None, ["Kill switch on"], FAILED_AT)
    sender.http_post = lambda url, **kwargs: FakeResponse(403)

    resent = sender.retry_failed()

    assert (resent, len(sender.failed_log.pending()), sender.failed_log.dropped()) == (0, 1, [])

def test_parts_with_no_way_to_post_dont_use_resend_slots(log_path):
    """Skip saved parts whose kind has no channel any more without counting them, so they can't block the rest"""
    sender = notifier(FakeDiscord(), log_path)
    for i in range(NOTIFY_RETRY_BATCH + 2):
        sender.failed_log.save("audit", None, [f"stuck {i}"], FAILED_AT)
    sender.failed_log.save("routine", None, ["good"], FAILED_AT + timedelta(minutes=1))

    resent = sender.retry_failed()

    assert resent == 1

def test_resend_stops_once_the_bot_is_down(log_path):
    """Stop the batch after the bot's first outage"""
    calls = []
    sender = notifier(FakeDiscord(), log_path)
    for i in range(3):
        sender.failed_log.save("critical", None, [f"critical {i}"], FAILED_AT)

    def down(url, json=None, headers=None, timeout=None):
        calls.append(url)
        return FakeResponse(503)

    sender.http_post = down

    sender.retry_failed()

    assert len(calls) == 1

def test_two_threads_resending_post_each_part_once(log_path):
    """Post each saved part once when the cycle and the heartbeat resend at the same time"""
    calls = []
    sender = notifier(FakeDiscord(), log_path)
    for i in range(5):
        sender.failed_log.save("routine", None, [f"message {i}"], FAILED_AT)

    def slow_post(url, json=None, headers=None, timeout=None):
        calls.append(json["content"])
        time.sleep(0.01)
        return FakeResponse(200)

    sender.http_post = slow_post
    threads = [threading.Thread(target=sender.retry_failed) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(calls) == 5

def critical_channel_answers(status, calls=None):
    """Return a fake Discord post that answers status for the critical channel and 200 for the rest"""
    def post(url, json=None, headers=None, timeout=None):
        if calls is not None:
            calls.append((url.split("/channels/")[1].split("/")[0], json["content"]))
        return FakeResponse(status if CRITICAL in url else 200)

    return post

def refused_everywhere_but_routine(calls):
    """Return a fake Discord post that refuses (403) the critical and health channels and takes the rest"""
    def post(url, json=None, headers=None, timeout=None):
        channel = url.split("/channels/")[1].split("/")[0]
        calls.append(channel)
        return FakeResponse(403 if channel in (CRITICAL, HEALTH) else 200)

    return post

def test_rotate_carries_the_given_kinds_into_the_new_file(log_path):
    """Keep waiting parts of the given kinds in the new file, marked carried with their first failure time; the day's
    file keeps everything"""
    failed = FailedLog(log_path)
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)
    failed.save("routine", None, ["Market is open"], FAILED_AT)

    rotation = failed.rotate(date(2026, 11, 27), carry=("critical",))

    assert [(entry.kind, entry.message, entry.failed_at, entry.origin) for entry in failed.pending()] == \
           [("critical", "Kill switch on", FAILED_AT, "carried")]
    assert len(FailedLog(rotation.path).pending()) == 2

def test_rotation_reports_the_days_unsent_parts_and_what_it_carried(log_path):
    """Return, from the same read as the rename, the day's own parts that never went out (waiting or dropped) and the
    parts carried; carried parts and report lines aren't the day's own"""
    failed = FailedLog(log_path)
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)
    failed.save("routine", None, ["dropped", "sent"], FAILED_AT)
    dropped, sent = [entry.id for entry in failed.pending() if entry.kind == "routine"]
    failed.mark_dropped(dropped, "status 400")
    failed.mark_sent(sent)
    failed.save("critical", None, ["3 messages couldn't be delivered"], FAILED_AT, origin="report")

    first = failed.rotate(date(2026, 11, 27), carry=("critical",))
    second = failed.rotate(date(2026, 11, 28), carry=("critical",))

    assert ([entry.message for entry in first.unsent], [entry.message for entry in first.carried]) == \
           (["Kill switch on", "dropped"], ["Kill switch on"])
    assert ([entry.message for entry in second.unsent], [entry.message for entry in second.carried]) == \
           ([], ["Kill switch on"])

def test_critical_saved_just_before_the_rename_is_carried(log_path):
    """Carry a critical saved by another thread right before the file is renamed, so it's never left in the day's
    file"""
    class LateSave(FailedLog):
        """A FailedLog that gets one more critical saved just as the report renames it"""

        def rotate(self, *args, **kwargs):
            self.save("critical", None, ["Arrived late"], FAILED_AT)
            return super().rotate(*args, **kwargs)

    sender = Notifier(environment="paper", token=None, routes=ROUTES, http_post=FakeDiscord(), sleep=lambda s: None,
                      failed_log=LateSave(log_path), clock=FakeClock())
    sender.failed_log.save("routine", None, ["one"], FAILED_AT)

    sender.report_failed()

    assert "Arrived late" in [entry.message for entry in sender.failed_log.pending() if entry.origin == "carried"]

CARRIED_PART = {"id": "c1", "failed_at": FAILED_AT.isoformat(), "kind": "critical", "asset": None,
                "message": "Kill switch on", "origin": "carried"}

def write_lines(path, *records):
    """Write records to path, one per line: a dict as JSON, a string as it is"""
    path.write_text("".join((json.dumps(record) if isinstance(record, dict) else record) + "\n"
                            for record in records), encoding="utf-8")

def carry_of(log_path):
    """Return where log_path's carry is written"""
    return log_path.with_name(f"{log_path.name}.carry")

def test_carried_part_keeps_its_id(log_path):
    """Carry a part under its own id, so moving it in twice, or next to its original, waits it once"""
    failed = FailedLog(log_path)
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)
    [original] = failed.pending()

    failed.rotate(date(2026, 11, 27), carry=("critical",))

    assert [(entry.id, entry.origin) for entry in failed.pending()] == [(original.id, "carried")]

def test_rotation_that_carries_logs_no_unreadable_line(log_path, caplog):
    """Leave nothing in the new file that reads as a broken line"""
    failed = FailedLog(log_path)
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)

    with caplog.at_level(logging.WARNING, logger="health"):
        failed.rotate(date(2026, 11, 27), carry=("critical",))
        failed.pending()

    assert "Unreadable" not in caplog.text

def test_carry_left_behind_is_moved_in(log_path):
    """Move the parts a carry left behind into the file when it's opened, and remove the carry"""
    write_lines(carry_of(log_path), CARRIED_PART)

    failed = FailedLog(log_path)

    assert ([entry.message for entry in failed.pending()], carry_of(log_path).exists()) == (["Kill switch on"], False)

def test_carry_whose_parts_are_already_in_the_file_adds_nothing(log_path):
    """Add no second copy of a part already in the file: a carry whose rename never happened, or one moved in just
    before a crash stopped its removal"""
    write_lines(log_path, {**CARRIED_PART, "origin": "failed"})
    write_lines(carry_of(log_path), CARRIED_PART)

    failed = FailedLog(log_path)

    assert ([entry.message for entry in failed.pending()], len(lines(log_path)), carry_of(log_path).exists()) == \
           (["Kill switch on"], 1, False)

def test_carry_that_cant_be_removed_is_never_added_twice(log_path, monkeypatch, caplog):
    """Add a carry's parts once even while the carry can't be removed (a file lock), across reads and restarts, and
    log that once"""
    write_lines(carry_of(log_path), CARRIED_PART)
    unlink = Path.unlink

    def locked(self, *args, **kwargs):
        if self == carry_of(log_path):
            raise OSError("file in use")
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)

    with caplog.at_level(logging.WARNING, logger="health"):
        failed = FailedLog(log_path)
        failed.pending()
        failed.pending()
    logged = caplog.text.count("Couldn't move")
    restarted = FailedLog(log_path)

    assert ([entry.message for entry in restarted.pending()], len(lines(log_path)), logged) == \
           (["Kill switch on"], 1, 1)

def test_rename_that_fails_leaves_each_critical_waiting_once(log_path, monkeypatch):
    """Leave each critical waiting once when the day's file can't be renamed (a lock held by another program): now,
    after a restart and after the next rotation"""
    failed = FailedLog(log_path)
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)
    rename = Path.rename
    refusals = [OSError("file in use")]

    def locked_once(self, target):
        if self == log_path and refusals:
            raise refusals.pop()
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", locked_once)

    with pytest.raises(OSError):
        failed.rotate(date(2026, 11, 27), carry=("critical",))

    assert [entry.message for entry in FailedLog(log_path).pending()] == ["Kill switch on"]
    failed.rotate(date(2026, 11, 27), carry=("critical",))
    assert [entry.message for entry in failed.pending()] == ["Kill switch on"]

def test_carry_write_that_fails_leaves_each_critical_waiting_once(log_path, monkeypatch):
    """Leave the day's file in place when the carry can't be finished (a full disk), so each critical waits once"""
    failed = FailedLog(log_path)
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)
    add_to_carry = FailedLog._add_to_carry

    def disk_full(self, carried):
        add_to_carry(self, carried)
        raise OSError("disk full")

    monkeypatch.setattr(FailedLog, "_add_to_carry", disk_full)

    with pytest.raises(OSError):
        failed.rotate(date(2026, 11, 27), carry=("critical",))

    assert ([entry.message for entry in failed.pending()], carry_of(log_path).exists()) == (["Kill switch on"], False)

def test_carry_that_cant_be_moved_in_after_the_rename_waits_only_until_the_next_read(log_path, monkeypatch, caplog):
    """Finish the rotation when the carried parts can't be moved into the new file yet, and move them in at the next
    read (the resend every minute), not the next day"""
    failed = FailedLog(log_path)
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)
    open_file = Path.open
    refusals = [OSError("file in use")]

    def locked_once(self, mode="r", *args, **kwargs):
        if self == log_path and "a" in mode and refusals:
            raise refusals.pop()
        return open_file(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", locked_once)

    with caplog.at_level(logging.WARNING, logger="health"):
        rotation = failed.rotate(date(2026, 11, 27), carry=("critical",))

    assert [entry.message for entry in rotation.carried] == ["Kill switch on"]
    assert "Couldn't move" in caplog.text
    assert [entry.message for entry in failed.pending()] == ["Kill switch on"]

def test_carry_that_cant_be_moved_in_is_logged_and_kept(log_path, caplog):
    """Log a carry that can't be moved into the file and keep it for later, never raising at startup"""
    write_lines(carry_of(log_path), CARRIED_PART)
    log_path.mkdir()

    with caplog.at_level(logging.WARNING, logger="health"):
        FailedLog(log_path)

    assert carry_of(log_path).exists()
    assert "Couldn't move" in caplog.text

def test_carry_with_unreadable_lines_keeps_its_readable_parts(log_path):
    """Move in a carry's readable parts past lines that can't be read, even nesting too deep to parse, never raising"""
    write_lines(carry_of(log_path), "not json", "[" * 100_000, CARRIED_PART)

    failed = FailedLog(log_path)

    assert ([entry.message for entry in failed.pending()], carry_of(log_path).exists()) == (["Kill switch on"], False)

def test_rotation_first_moves_in_a_carry_left_from_before(log_path):
    """Move in a carry left from before ahead of rotating, so neither its parts nor the day's are lost or doubled"""
    failed = FailedLog(log_path)
    write_lines(carry_of(log_path), {**CARRIED_PART, "message": "Left from before"})
    failed.save("critical", None, ["Kill switch on"], FAILED_AT)

    failed.rotate(date(2026, 11, 27), carry=("critical",))

    assert sorted(entry.message for entry in failed.pending()) == ["Kill switch on", "Left from before"]

def test_carry_moved_in_after_a_cut_off_line_is_still_read(log_path):
    """Start a new line before moving in a carry, when a crash cut the file's last line off"""
    log_path.write_text('{"id": "ab', encoding="utf-8")
    write_lines(carry_of(log_path), CARRIED_PART)

    assert [entry.message for entry in FailedLog(log_path).pending()] == ["Kill switch on"]

def test_report_line_is_not_carried_into_the_next_day(log_path):
    """Leave yesterday's report line in yesterday's file, so report lines can't pile up day after day"""
    clock = FakeClock(datetime(2026, 11, 27, 21, 30, tzinfo=timezone.utc))
    sender = notifier(FakeDiscord(), log_path, clock=clock, token=None)
    sender.send("critical", "Kill switch on")
    sender.report_failed()
    clock.now += timedelta(days=1)

    sender.report_failed()

    pending = sender.failed_log.pending()
    assert [entry.message for entry in pending if entry.origin == "carried"] == [f"Kill switch on {DISCORD_MENTION}"]
    assert [entry.origin for entry in pending].count("report") == 1

def test_report_counts_only_the_days_own_failures(log_path, caplog):
    """Count only parts that failed since the last report, and name the critical ones still waiting from before"""
    clock = FakeClock(datetime(2026, 11, 27, 21, 30, tzinfo=timezone.utc))
    sender = notifier(FakeDiscord(), log_path, clock=clock, token=None)
    sender.send("critical", "Kill switch on")
    first = sender.report_failed()
    clock.now += timedelta(days=1)

    with caplog.at_level(logging.WARNING, logger="health"):
        second = sender.report_failed()

    assert (first, second) == (1, 0)
    assert "Critical Discord messages still waiting: 1;" in caplog.text

def test_sent_critical_is_not_carried_and_leaves_no_new_file(log_path):
    """Carry nothing when every critical was resent, and start the next day with no file"""
    sender = notifier(FakeDiscord(down=True), log_path)
    sender.send("critical", "Kill switch on")
    sender.http_post.down = False
    sender.retry_failed()

    waiting = sender.report_failed()

    assert (waiting, log_path.exists()) == (0, False)

def test_two_reports_carry_each_critical_once(log_path):
    """Carry a waiting critical once per report, never doubling it"""
    clock = FakeClock(datetime(2026, 11, 27, 21, 30, tzinfo=timezone.utc))
    sender = notifier(FakeDiscord(), log_path, clock=clock, token=None)
    sender.send("critical", "Kill switch on")

    for _ in range(2):
        sender.report_failed()
        clock.now += timedelta(days=1)

    assert [entry.message for entry in sender.failed_log.pending() if entry.origin != "report"] == \
           [f"Kill switch on {DISCORD_MENTION}"]

def test_critical_refused_by_both_channels_doesnt_block_the_rest(log_path):
    """Try a critical both channels refuse once per process, so a pile of them can't keep newer parts waiting"""
    sender = notifier(FakeDiscord(), log_path)
    for i in range(NOTIFY_RETRY_BATCH):
        sender.failed_log.save("critical", None, [f"stuck {i}"], FAILED_AT)
    sender.failed_log.save("routine", None, ["good"], FAILED_AT + timedelta(minutes=1))
    calls = []
    sender.http_post = refused_everywhere_but_routine(calls)

    first, second = sender.retry_failed(), sender.retry_failed()

    assert (first, second) == (0, 1)
    assert (calls.count(CRITICAL), calls[-1]) == (NOTIFY_RETRY_BATCH, ROUTINE)

def test_refused_criticals_are_tried_again_once_a_critical_posts(log_path):
    """Try the refused criticals again once a critical alert gets through, since the channel may work now"""
    sender = notifier(FakeDiscord(), log_path)
    sender.failed_log.save("critical", None, ["stuck"], FAILED_AT)
    sender.http_post = refused_everywhere_but_routine([])
    sender.retry_failed()
    sender.http_post = FakeDiscord()
    sender.send("critical", "Kill switch on")

    resent = sender.retry_failed()

    assert (resent, sender.failed_log.pending()) == (1, [])

def test_resent_critical_sent_to_health_keeps_its_whole_text(log_path):
    """Leave room for both markers, so a full-size critical resent to health keeps its end and its mention"""
    part = "w" * (PART_LIMIT - len(DISCORD_MENTION) - 1) + f" {DISCORD_MENTION}"
    sender = notifier(FakeDiscord(), log_path)
    sender.failed_log.save("critical", None, [part], FAILED_AT)
    calls = []
    sender.http_post = critical_channel_answers(404, calls)

    sender.retry_failed()

    health = [content for channel, content in calls if channel == HEALTH]
    assert len(health) == 1 and health[0].endswith(part) and len(health[0]) <= DISCORD_MAX_MESSAGE_CHARS

def test_critical_held_before_a_restart_is_not_saved_again(log_path):
    """Save a critical with nowhere to go once even across a restart, so it isn't sent twice once the token comes"""
    first = notifier(FakeDiscord(), log_path, token=None)
    first.send("critical", "Kill switch on")
    restarted = notifier(FakeDiscord(), log_path, token=None)

    restarted.send("critical", "Kill switch on")

    assert len(restarted.failed_log.pending()) == 1

def test_same_critical_after_its_resend_is_saved_again(log_path):
    """Save a critical again when the same alert happens after the first one went out"""
    sender = notifier(FakeDiscord(down=True), log_path)
    sender.send("critical", "Kill switch on")
    sender.http_post.down = False
    sender.retry_failed()
    sender.token = None

    sender.send("critical", "Kill switch on")

    assert len(sender.failed_log.pending()) == 1

def test_part_whose_sent_mark_cant_be_written_is_not_posted_again(log_path, caplog):
    """Keep a posted part from being posted every minute when its sent mark can't be written, log it, and go on
    with the batch"""
    class NoMarks(FailedLog):
        """A FailedLog whose sent marks fail, like a full disk"""

        def mark_sent(self, message_id):
            raise OSError("disk full")

    discord = FakeDiscord()
    sender = Notifier(environment="paper", token="bot-token", routes=ROUTES, http_post=discord, sleep=lambda s: None,
                      failed_log=NoMarks(log_path), clock=FakeClock())
    sender.failed_log.save("routine", None, ["one", "two"], FAILED_AT)

    with caplog.at_level(logging.ERROR, logger="health"):
        first = sender.retry_failed()
    second = sender.retry_failed()

    assert (first, second, len(discord.calls)) == (2, 0, 2)
    assert "Couldn't mark a resent Discord part sent" in caplog.text

def test_line_cut_off_by_a_crash_doesnt_swallow_the_next_part(log_path):
    """Start a new line after one a crash cut off mid-write, so the next saved part is still read"""
    log_path.write_text('{"id": "ab', encoding="utf-8")
    failed = FailedLog(log_path)

    failed.save("critical", None, ["Kill switch on"], FAILED_AT)

    assert [entry.message for entry in failed.pending()] == ["Kill switch on"]

def test_report_names_waiting_criticals_once_without_calling_them_older(log_path):
    """Say how many criticals are still waiting without calling the day's own ones earlier days' messages"""
    discord = FakeDiscord(down=True)
    sender = notifier(discord, log_path, clock=FakeClock(datetime(2026, 11, 27, 21, 30, tzinfo=timezone.utc)))
    sender.send("critical", "Kill switch on")
    discord.down, discord.calls = False, []

    sender.report_failed()

    assert "earlier days" not in discord.contents()[0]
    assert "Critical Discord messages still waiting: 1;" in discord.contents()[0]

def test_part_resent_without_its_sent_mark_is_not_carried_or_counted(log_path):
    """Treat a resent part whose sent mark couldn't be written as sent at the report, so it isn't carried into the
    next day and posted again, nor counted as undelivered"""
    class NoMarks(FailedLog):
        """A FailedLog whose sent marks fail, like a full disk"""

        def mark_sent(self, message_id):
            raise OSError("disk full")

    discord = FakeDiscord()
    sender = Notifier(environment="paper", token="bot-token", routes=ROUTES, http_post=discord, sleep=lambda s: None,
                      failed_log=NoMarks(log_path), clock=FakeClock())
    sender.failed_log.save("critical", None, ["Kill switch on"], FAILED_AT)
    sender.retry_failed()

    waiting = sender.report_failed()
    sender.retry_failed()

    posts = [content for content in discord.contents() if "Kill switch on" in content]
    assert (waiting, len(posts)) == (0, 1)

def test_long_part_saved_earlier_still_fits_on_health(log_path):
    """Keep a critical sent to health within Discord's limit even when its part was saved before the refusal marker
    had room, so it isn't refused for its length and parked for good"""
    part = "w" * (DISCORD_MAX_MESSAGE_CHARS - 40)
    sender = notifier(FakeDiscord(), log_path)
    sender.failed_log.save("critical", None, [part], FAILED_AT)
    calls = []
    sender.http_post = critical_channel_answers(403, calls)

    sender.retry_failed()

    health = [content for channel, content in calls if channel == HEALTH]
    assert len(health) == 1 and len(health[0]) <= DISCORD_MAX_MESSAGE_CHARS

def test_refused_critical_with_no_health_channel_says_it_waits(log_path, caplog):
    """Log that refused critical alerts wait, not that they go to health, when health has no channel"""
    routes = {"paper": {**ROUTES["paper"], "health": None}}
    sender = notifier(FakeDiscord(), log_path, routes=routes)
    sender.http_post = critical_channel_answers(403)

    with caplog.at_level(logging.WARNING, logger="health"):
        sender.send("critical", "Kill switch on")

    assert "go to health" not in caplog.text
    assert "saved and wait" in caplog.text

def test_critical_with_nowhere_to_go_is_saved_when_the_file_cant_be_read(log_path, caplog):
    """Save a critical with no channel or token even when the check for an already-waiting copy can't read the file"""
    class Unreadable(FailedLog):
        """A FailedLog whose reads fail, like a file another program holds"""

        def pending(self):
            raise OSError("file in use")

    sender = Notifier(environment="paper", token=None, routes=ROUTES, http_post=FakeDiscord(), sleep=lambda s: None,
                      failed_log=Unreadable(log_path), clock=FakeClock())

    with caplog.at_level(logging.WARNING, logger="health"):
        sender.send("critical", "Kill switch on")

    assert [line["message"] for line in lines(log_path)] == [f"Kill switch on {DISCORD_MENTION}"]
    assert "Couldn't check" in caplog.text

def test_critical_with_nowhere_to_go_saves_only_its_parts_not_waiting(log_path):
    """Save only the parts of a long critical that aren't already waiting, never a second copy of the others"""
    long = " ".join(["word"] * (PART_LIMIT // 5 + 50))
    sender = notifier(FakeDiscord(), log_path, token=None)
    sender.send("critical", long)
    first, second = sender.failed_log.pending()
    sender.failed_log.mark_sent(second.id)

    sender.send("critical", long)

    assert sorted(entry.message for entry in sender.failed_log.pending()) == sorted([first.message, second.message])

def test_critical_posted_to_health_lets_parked_criticals_try_again(log_path, caplog):
    """Try parked criticals again once a critical reaches health, without logging the refusal a second time"""
    sender = notifier(FakeDiscord(), log_path)
    sender.failed_log.save("critical", None, ["stuck"], FAILED_AT)
    sender.http_post = refused_everywhere_but_routine([])
    sender.retry_failed()
    sender.http_post = critical_channel_answers(403)
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger="health"):
        sender.send("critical", "Kill switch on")
        resent = sender.retry_failed()

    assert (resent, sender.failed_log.pending()) == (1, [])
    assert "critical channel refused a message" not in caplog.text
