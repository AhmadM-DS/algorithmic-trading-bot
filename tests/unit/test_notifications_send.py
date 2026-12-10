"""
test_notifications_send.py
Unit tests for notifications' send: routing, the bot token, saving critical alerts that can't go out and
alert-on-change logging, with a fake Discord
"""

#Standard Library
import logging

#Third Party Libraries
import pytest
import requests

#Local Imports
import credentials
import notifications
from config.constants import DISCORD_MAX_MESSAGE_CHARS, DISCORD_MENTION
from notifications.failed import FailedLog
from notifications.routing import check_routes
from notifications.sender import PART_LIMIT, Notifier

CRITICAL = "100000000000000001"
HEALTH = "100000000000000002"
ROUTINE = "100000000000000003"
DAY_TRADES = "100000000000000004"
RETIRED_HOOK = "https://discord.com/api/webhooks/1/fake"

ROUTES = {"paper": {"critical": CRITICAL, "health": HEALTH, "routine": ROUTINE, "audit": None,
                    "trades": {"day": DAY_TRADES, "options": None}}}

class FakeResponse:
    """Just enough of a requests.Response: a status and a JSON body"""
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self.body = body

    def json(self):
        return self.body

class FakeDiscord:
    """Answer every post with the next queued answer (200 when none is queued) and record each call"""
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "content": json["content"], "headers": headers})
        answer = self.answers.pop(0) if self.answers else FakeResponse()
        if isinstance(answer, Exception):
            raise answer
        return answer

    def channels(self):
        return [call["url"].split("/channels/")[1].split("/")[0] for call in self.calls]

def notifier(discord, token="bot-token", routes=ROUTES, environment="paper", failed_log=None):
    """Build a Notifier on the fake Discord that never sleeps"""
    return Notifier(environment=environment, token=token, routes=routes, http_post=discord,
                    sleep=lambda seconds: None, failed_log=failed_log)

def test_message_goes_to_its_kinds_channel_with_the_bot_token():
    """Post a routine message to the routine channel, authorized as the bot"""
    discord = FakeDiscord()

    sent = notifier(discord).send("routine", "Market is open")

    assert sent is True
    assert discord.calls == [{"url": f"https://discord.com/api/v10/channels/{ROUTINE}/messages",
                              "content": "Market is open", "headers": {"Authorization": "Bot bot-token"}}]

def test_asset_message_goes_to_that_assets_channel():
    """Post a day trade to the day trades channel"""
    discord = FakeDiscord()

    notifier(discord).send("trades", "Bought AAPL", asset="day")

    assert discord.channels() == [DAY_TRADES]

def test_critical_mentions_the_owner_once():
    """Add the owner's mention to a critical message, never twice"""
    discord = FakeDiscord()
    sender = notifier(discord)

    sender.send("critical", "Kill switch on")
    sender.send("critical", f"Bot crashed {DISCORD_MENTION}")

    assert [call["content"] for call in discord.calls] == [f"Kill switch on {DISCORD_MENTION}",
                                                           f"Bot crashed {DISCORD_MENTION}"]

def test_other_kinds_get_no_mention():
    """Leave the mention off anything that isn't critical"""
    discord = FakeDiscord()

    notifier(discord).send("health", "Cycle overran")

    assert DISCORD_MENTION not in discord.calls[0]["content"]

def test_secret_in_a_message_is_redacted(use_secrets):
    """Mask a secret's value, read through credentials, before it leaves the bot"""
    use_secrets({"DB_PASSWORD": "hunter2-secret"})
    credentials.get("DB_PASSWORD")
    discord = FakeDiscord()

    notifier(discord).send("routine", "login failed with hunter2-secret")

    assert discord.calls[0]["content"] == "login failed with ********"

def test_long_message_is_posted_in_parts():
    """Post a message over Discord's limit as several parts, in order"""
    discord = FakeDiscord()
    text = "\n".join(["x" * 1500, "y" * 1500])

    sent = notifier(discord).send("routine", text)

    assert sent is True
    assert [call["content"] for call in discord.calls] == ["x" * 1500, "y" * 1500]

def test_failed_part_stops_the_rest():
    """Stop posting a message's remaining parts once one part fails"""
    discord = FakeDiscord(FakeResponse(), FakeResponse(503))
    text = "\n".join(["x" * 1500, "y" * 1500, "z" * 1500])

    sent = notifier(discord).send("routine", text)

    assert sent is False
    assert len(discord.calls) == 2

def test_without_token_critical_is_saved_for_resending(tmp_path):
    """Save a critical alert that can't be posted while the bot token is missing, so it goes out once it's set"""
    discord = FakeDiscord()
    failed = FailedLog(tmp_path / "notifications_failed_bot.log")

    sent = notifier(discord, token=None, failed_log=failed).send("critical", "Kill switch on")

    assert (sent, discord.calls) == (False, [])
    assert [(entry.kind, entry.message) for entry in failed.pending()] == [("critical",
                                                                             f"Kill switch on {DISCORD_MENTION}")]

def test_without_token_other_kinds_are_not_saved(tmp_path):
    """Save only critical alerts while the bot token is missing; the rest are only logged"""
    failed = FailedLog(tmp_path / "notifications_failed_bot.log")

    notifier(FakeDiscord(), token=None, failed_log=failed).send("routine", "Market is open")

    assert failed.pending() == []

def test_without_token_other_kinds_are_only_logged(caplog):
    """Log a non-critical message instead of posting while the bot token isn't set up"""
    discord = FakeDiscord()

    with caplog.at_level(logging.INFO, logger="routine"):
        sent = notifier(discord, token=None).send("routine", "Market is open")

    assert (sent, discord.calls) == (False, [])
    assert "Market is open" in caplog.text

def test_kind_without_channel_yet_is_only_logged():
    """Log a listed kind whose channel isn't filled in yet, without a "no route" warning"""
    discord = FakeDiscord()

    sent = notifier(discord).send("audit", "Audit passed")

    assert (sent, discord.calls) == (False, [])

def test_critical_without_channel_yet_is_saved_not_posted(tmp_path):
    """Save critical for resending when the environment's critical channel isn't filled in yet, posting nowhere"""
    discord = FakeDiscord()
    failed = FailedLog(tmp_path / "notifications_failed_bot.log")
    routes = {"paper": {"critical": None, "*": ROUTINE}}

    sent = notifier(discord, routes=routes, failed_log=failed).send("critical", "Kill switch on")

    assert (sent, discord.calls, len(failed.pending())) == (False, [], 1)

def test_critical_never_reads_a_webhook(use_secrets):
    """Leave a retired DISCORD_CRITICAL_HOOK in the secret store unread and unused, even with no bot token"""
    backend = use_secrets({"DISCORD_CRITICAL_HOOK": RETIRED_HOOK})
    discord = FakeDiscord()
    sender = Notifier(environment="paper", token=None, routes=ROUTES, http_post=discord, sleep=lambda s: None)

    sender.send("critical", "Kill switch on")

    assert (discord.calls, backend.reads) == ([], [])

def test_without_token_critical_is_logged(caplog):
    """Log a critical message when the bot isn't set up, without raising"""
    discord = FakeDiscord()
    sender = Notifier(environment="paper", token=None, routes=ROUTES, http_post=discord, sleep=lambda s: None)

    with caplog.at_level(logging.INFO):
        sent = sender.send("critical", "Kill switch on")

    assert (sent, discord.calls) == (False, [])
    assert "Kill switch on" in caplog.text

def test_unknown_kind_goes_to_health_with_a_prefix():
    """Send a misspelled kind to the health channel, marked so the bug is seen"""
    discord = FakeDiscord()

    notifier(discord).send("critcal", "Kill switch on")

    assert discord.channels() == [HEALTH]
    assert discord.calls[0]["content"] == "[no route: critcal/None] Kill switch on"

def test_unknown_route_is_logged_once(caplog):
    """Warn once per missing route, not on every message"""
    discord = FakeDiscord()
    sender = notifier(discord)

    with caplog.at_level(logging.WARNING, logger="health"):
        sender.send("trades", "Bought SPY", asset="swing")
        sender.send("trades", "Sold SPY", asset="swing")

    assert caplog.text.count("No Discord route") == 1
    assert discord.channels() == [HEALTH, HEALTH]

def test_discord_down_and_back_are_logged_once_each(caplog):
    """Log one line when posting starts failing and one when it works again"""
    discord = FakeDiscord(FakeResponse(503), FakeResponse(503), FakeResponse(200))
    sender = notifier(discord)

    with caplog.at_level(logging.INFO, logger="health"):
        results = [sender.send("routine", "one"), sender.send("routine", "two"), sender.send("routine", "three")]

    assert results == [False, False, True]
    assert caplog.text.count("Discord posting failed") == 1
    assert caplog.text.count("Discord posting works again") == 1

@pytest.mark.parametrize("error", [requests.ConnectionError("down"), RuntimeError("bug")])
def test_send_never_raises(error):
    """Return False instead of raising, even on an unexpected error"""
    discord = FakeDiscord(error)

    sent = notifier(discord).send("routine", "Market is open")

    assert sent is False

def test_empty_message_is_not_posted():
    """Post nothing for an empty message"""
    discord = FakeDiscord()

    sent = notifier(discord).send("routine", "")

    assert (sent, discord.calls) == (False, [])

@pytest.mark.parametrize("helper", ["send_critical", "send_routine", "send_trades"])
def test_old_send_helpers_are_gone(helper):
    """Offer only send(kind, message, asset): the old server's helpers are retired"""
    assert not hasattr(notifications, helper)

def test_configure_routes_later_sends(monkeypatch, tmp_path):
    """Use the configured environment, token and routes for every send after configure"""
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    discord = FakeDiscord()

    problems = notifications.configure("paper", "bot-token", ROUTES, process="bot", log_dir=tmp_path,
                                       http_post=discord, sleep=lambda s: None)
    notifications.send("health", "Cycle overran")

    assert problems == []
    assert discord.channels() == [HEALTH]

def test_configure_returns_bad_entries_without_alerting_them(monkeypatch, tmp_path):
    """Return each skipped entry for the caller to alert and record, and route the rest"""
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    discord = FakeDiscord()
    routes = {"paper": {"critical": CRITICAL, "health": "#health", "routine": ROUTINE}}

    problems = notifications.configure("paper", "bot-token", routes, process="bot", log_dir=tmp_path,
                                       http_post=discord, sleep=lambda s: None)
    notifications.send("routine", "still routed")

    assert len(problems) == 1 and "health" in problems[0]
    assert discord.channels() == [ROUTINE]

def test_configure_reports_an_environment_without_routes(monkeypatch, tmp_path):
    """Report an environment the table has no routes for; its critical alerts are saved, never posted"""
    monkeypatch.setattr(notifications, "_notifier", notifications._notifier)
    discord = FakeDiscord()

    problems = notifications.configure("staging", "bot-token", ROUTES, process="bot", log_dir=tmp_path,
                                       http_post=discord, sleep=lambda s: None)
    notifications.send("critical", "Act now")

    assert len(problems) == 1
    assert discord.calls == []
    assert (tmp_path / "notifications_failed_bot.log").exists()

@pytest.mark.parametrize("routes", [{"paper": {"health": HEALTH}}, {"paper": {"critical": 1234, "health": HEALTH}}])
def test_critical_without_a_usable_route_is_never_sent_to_health(routes):
    """Never reroute critical to health: with its route missing or mistyped it isn't posted at all"""
    discord = FakeDiscord()
    clean, _ = check_routes(routes)

    sent = notifier(discord, routes=clean).send("critical", "Kill switch on")

    assert (sent, discord.calls) == (False, [])

def test_critical_with_nowhere_to_go_warns_once_and_logs_each_text(caplog):
    """Warn once that critical alerts can't be posted, and still log each alert's text"""
    sender = Notifier(environment="paper", token=None, routes=ROUTES, http_post=FakeDiscord(), sleep=lambda s: None)

    with caplog.at_level(logging.INFO, logger="health"):
        sender.send("critical", "Kill switch on")
        sender.send("critical", "Drawdown limit hit")

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1 and "no channel or token" in warnings[0].getMessage()
    assert "Kill switch on" in caplog.text and "Drawdown limit hit" in caplog.text

def test_same_critical_with_nowhere_to_go_is_saved_once(tmp_path):
    """Save an identical critical alert once while it can't be posted, so a repeating alert can't fill the file"""
    failed = FailedLog(tmp_path / "notifications_failed_bot.log")
    sender = notifier(FakeDiscord(), token=None, failed_log=failed)

    for _ in range(3):
        sender.send("critical", "Kill switch on")

    assert len(failed.pending()) == 1

def test_critical_refused_by_its_channel_goes_to_health_marked():
    """Post a critical alert its channel refuses (403) to the health channel once, marked with why"""
    calls = []

    def critical_refused(url, json=None, headers=None, timeout=None):
        calls.append((url.split("/channels/")[1].split("/")[0], json["content"]))
        return FakeResponse(403 if CRITICAL in url else 200)

    sent = notifier(critical_refused).send("critical", "Kill switch on")

    assert sent is True
    assert [channel for channel, _ in calls] == [CRITICAL, HEALTH]
    assert calls[1][1] == f"[critical channel refused: status 403] Kill switch on {DISCORD_MENTION}"

def test_critical_channel_refusal_is_warned_once_and_its_recovery_once(caplog):
    """Warn once when the critical channel starts refusing and once when it takes critical alerts again"""
    answers = iter([403, 200, 403, 200, 200])
    post = lambda url, json=None, headers=None, timeout=None: FakeResponse(next(answers))
    sender = notifier(post)

    with caplog.at_level(logging.INFO, logger="health"):
        for message in ("one", "two", "three"):
            sender.send("critical", message)

    assert caplog.text.count("critical channel refused") == 1
    assert caplog.text.count("critical channel works again") == 1

def test_refused_message_doesnt_change_the_outage_state(caplog):
    """Log no "posting failed" for one refused message (400); only an outage changes the state"""
    discord = FakeDiscord(FakeResponse(400), FakeResponse(200))
    sender = notifier(discord)

    with caplog.at_level(logging.INFO, logger="health"):
        sender.send("routine", "bad one")
        sender.send("routine", "good one")

    assert "Discord posting failed" not in caplog.text
    assert "posting works again" not in caplog.text

def answers_by_channel(answers: dict, calls: list):
    """Return a fake Discord post answering each channel with its queued statuses (200 once a queue is empty)"""
    def post(url, json=None, headers=None, timeout=None):
        channel = url.split("/channels/")[1].split("/")[0]
        calls.append((channel, json["content"]))
        queue = answers.get(channel, [])
        return FakeResponse(queue.pop(0) if queue else 200)

    return post

def test_long_critical_its_channel_refuses_reaches_health_whole():
    """Post every part of a long critical its channel refuses to health within Discord's limit, mention included"""
    text = "\n".join("w" * (PART_LIMIT - 1) for _ in range(2))
    calls = []
    sender = notifier(answers_by_channel({CRITICAL: [403] * 5}, calls))

    sender.send("critical", text)

    health = [content for channel, content in calls if channel == HEALTH]
    assert len(health) == [channel for channel, _ in calls].count(CRITICAL)
    assert all(len(content) <= DISCORD_MAX_MESSAGE_CHARS for content in health)
    assert health[-1].endswith(DISCORD_MENTION)

def test_critical_during_an_outage_waits_and_never_goes_to_health(tmp_path):
    """Save a critical the bot couldn't post because Discord is down (503) and post nothing to health"""
    failed = FailedLog(tmp_path / "notifications_failed_bot.log")
    calls = []
    sender = notifier(answers_by_channel({CRITICAL: [503]}, calls), failed_log=failed)

    sent = sender.send("critical", "Kill switch on")

    assert (sent, [channel for channel, _ in calls], len(failed.pending())) == (False, [CRITICAL], 1)

def test_refused_critical_with_no_health_channel_is_saved(tmp_path):
    """Save a critical its channel refuses when the environment has no health channel to take it"""
    failed = FailedLog(tmp_path / "notifications_failed_bot.log")
    routes = {"paper": {**ROUTES["paper"], "health": None}}
    calls = []
    sender = notifier(answers_by_channel({CRITICAL: [403]}, calls), routes=routes, failed_log=failed)

    sent = sender.send("critical", "Kill switch on")

    assert (sent, [channel for channel, _ in calls], len(failed.pending())) == (False, [CRITICAL], 1)

def test_long_critical_with_only_its_second_part_refused_posts_each_part_once():
    """Post the first part to critical and only the refused second part to health, never repeating a part"""
    text = "\n".join(["first " + "w" * 1000, "second " + "w" * 1000])
    calls = []
    sender = notifier(answers_by_channel({CRITICAL: [200, 403]}, calls))

    sent = sender.send("critical", text)

    assert sent is True
    assert [channel for channel, _ in calls] == [CRITICAL, CRITICAL, HEALTH]
    assert calls[0][1].startswith("first") and "second" in calls[2][1]

def test_refused_critical_waits_when_health_is_down_too(tmp_path):
    """Save a critical its channel refuses when posting it to health hits an outage (503)"""
    failed = FailedLog(tmp_path / "notifications_failed_bot.log")
    calls = []
    sender = notifier(answers_by_channel({CRITICAL: [403], HEALTH: [503]}, calls), failed_log=failed)

    sent = sender.send("critical", "Kill switch on")

    assert (sent, [channel for channel, _ in calls], len(failed.pending())) == (False, [CRITICAL, HEALTH], 1)
