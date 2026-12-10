"""
sender.py
Send one message to its Discord channel with the bot token, saving what couldn't be posted and resending it
"""

#Standard Library
from datetime import datetime, timezone
import threading
import time
from zoneinfo import ZoneInfo

#Third Party Libraries
import requests

#Local Imports
from config.constants import (DISCORD_API_BASE, DISCORD_MAX_MESSAGE_CHARS, DISCORD_MAX_RETRY_SECONDS,
                              DISCORD_MENTION, DISCORD_TIMEOUT_SECONDS, MARKET_TIME_ZONE, NOTIFY_RETRY_BATCH)
from logger import ChangeLog, health_log, redact, routine_log
from notifications.discord import PostFailure, post_message, split_message
from notifications.failed import REPORT, FailedLog
from notifications.routing import resolve

CRITICAL = "critical"
FALLBACK = "health"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
OUTAGE = "outage"
UNPOSTED = "unposted"
REFUSED = "refused"

def _utc_now() -> datetime:
    """Return the current time in UTC"""
    return datetime.now(timezone.utc)

def _delay_marker(failed_at: datetime) -> str:
    """Return the prefix a resent part carries, e.g. "(delayed, first failed Nov 27 10:32 ET) " """
    local = failed_at.astimezone(ZoneInfo(MARKET_TIME_ZONE))
    return f"(delayed, first failed {MONTHS[local.month - 1]} {local.day} {local:%H:%M} ET) "

def _refused_marker(status: int) -> str:
    """Return the prefix a critical part sent to FALLBACK carries, e.g. "[critical channel refused: status 403] " """
    return f"[critical channel refused: status {status}] "

PART_LIMIT = (DISCORD_MAX_MESSAGE_CHARS - len(_delay_marker(datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)))
              - len(_refused_marker(404)))

class Notifier:
    """Holds one process's routing setup; no method raises

    A message is posted by the bot to its kind's channel, when the channel and the token are set. Without them it's
    logged, and a critical one is also saved to failed_log (when there is one, and the same text isn't already
    waiting), so it goes out once a restart brings them. A part the bot couldn't post is saved to failed_log and
    resent by retry_failed.

    A critical part its channel refuses on its own (403, 404, another 4xx: a lost permission or a wrong channel) goes
    once to the health channel, marked with why; one refused there too stays waiting. A critical is never dropped.
    Parts are split small enough that both markers fit.
    """
    def __init__(self, environment: str | None = None, token: str | None = None, routes: dict | None = None,
                 http_post=requests.post, sleep=time.sleep, failed_log: FailedLog | None = None, clock=_utc_now):
        self.environment = environment
        self.table = None if routes is None else routes.get(environment)
        self.token = token or None
        self.http_post = http_post
        self.sleep = sleep
        self.failed_log = failed_log
        self.clock = clock
        self.problems = ChangeLog(health_log)
        """Logged once when they start and once when they end: OUTAGE, UNPOSTED, REFUSED, ("unrouted", kind, asset)"""
        self.parked = set()
        """Ids of saved critical parts both channels refused; skipped by the resend until a critical gets through"""
        self.posted = set()
        """Ids of resent parts whose sent mark couldn't be written; never posted again by this process"""
        self.resend_lock = threading.Lock()

    def send(self, kind: str, message: str, asset: str | None = None) -> bool:
        """Send one message to the channel for its kind (and asset)

        Parameters:
            kind (str): One of routing.BOT_KINDS or routing.ASSET_KINDS
            message (str): The text; secrets are masked before it leaves
            asset (str | None): One of routing.ASSETS for a per-asset kind (see routing.feed)

        Returns:
            True when every part was posted, False when it was only logged or posting failed
        """
        try:
            return self._send(kind, message, asset)
        except Exception as error:
            health_log.error(f"Discord {kind}/{asset} not sent, unexpected {type(error).__name__}: {error}. "
                             f"Message: {message}")
            return False

    def retry_failed(self) -> int:
        """Resend saved parts: critical first, then oldest first, posting at most NOTIFY_RETRY_BATCH

        Without a token nothing is read. The batch stops at the bot's first outage. A part stays saved while the bot
        is down or it has nowhere to go; a non-critical one is dropped (logged, counted in the report) only when
        Discord refused it. A critical one both channels refuse is skipped until a critical gets through or the
        process restarts. One resend runs at a time.

        Returns:
            How many parts were resent
        """
        try:
            with self.resend_lock:
                return self._retry_failed()
        except Exception as error:
            health_log.error(f"Resending failed Discord messages stopped, unexpected {type(error).__name__}: {error}")
            return 0

    def report_failed(self) -> int:
        """Send one critical line saying how many of the day's parts went unsent (waiting or dropped) and how many
        critical ones are still waiting, then rotate the day's file

        Critical parts still waiting are carried into the new file (with their first failure time), so they're resent
        after the day ends; other kinds stay in the day's file. A line that can't be posted is saved to the new file;
        the next report replaces it, so lines never pile up.

        Returns:
            How many of the day's own parts were still unsent (carried parts and earlier report lines not counted)
        """
        try:
            with self.resend_lock:
                return self._report_failed()
        except Exception as error:
            health_log.error(f"Failed-message report stopped, unexpected {type(error).__name__}: {error}")
            return 0

    def _send(self, kind, message, asset):
        """Route, mark, split and post one message, saving what doesn't go out"""
        text = redact(message)
        if kind == CRITICAL and DISCORD_MENTION not in text:
            text = f"{text} {DISCORD_MENTION}"
        kind, asset, text = self._reroute(kind, asset, text)
        parts = split_message(text, PART_LIMIT)
        if not parts:
            health_log.warning(f"Empty Discord {kind} message not sent")
            return False
        url = self._url(kind, asset)
        if url is None:
            if kind == CRITICAL:
                self._hold(asset, text, parts)
            else:
                routine_log.info(f"Discord {kind} has no channel or token; logged only: {text}")
            return False
        for index, part in enumerate(parts):
            failure = self._deliver(kind, url, part)
            if failure:
                if self.failed_log is not None:
                    self.failed_log.save(kind, asset, parts[index:], self.clock())
                routine_log.info(f"Discord {kind} not delivered ({failure}): {text}")
                return False
        routine_log.info(f"Discord {kind}: {text}")
        return True

    def _hold(self, asset, text, parts):
        """Log a critical message that has no channel or token and save its parts for resending, leaving out any
        already waiting in the file (warn once); when the file can't be checked, every part is saved"""
        self.problems.failed(UNPOSTED, f"Discord critical alerts have no channel or token in {self.environment!r}; "
                                       "each is logged here and saved for resending once a restart brings them")
        health_log.info(f"Discord critical not posted (no channel or token): {text}")
        if self.failed_log is None:
            return
        try:
            waiting = {message.message for message in self.failed_log.pending() if message.kind == CRITICAL}
        except OSError as error:
            health_log.warning(f"Couldn't check whether a critical is already waiting ({type(error).__name__}: "
                               f"{error}); saving it anyway")
            waiting = set()
        missing = [part for part in parts if part not in waiting]
        if missing:
            self.failed_log.save(CRITICAL, asset, missing, self.clock())

    def _deliver(self, kind, url, part) -> PostFailure | None:
        """Post one part; a critical part its channel refuses goes once to FALLBACK, marked (see Notifier)"""
        failure = self._post(url, part)
        if kind != CRITICAL or (failure is not None and failure.outage):
            return failure
        if failure is None:
            self.problems.recovered(REFUSED, "Discord's critical channel works again")
            self.parked.clear()
            return None
        fallback = self._url(FALLBACK, None)
        if fallback is None:
            self.problems.failed(REFUSED, f"Discord's critical channel refused a message ({failure}); critical alerts "
                                          f"are saved and wait, since {FALLBACK} has no channel")
            return failure
        self.problems.failed(REFUSED, f"Discord's critical channel refused a message ({failure}); critical alerts go "
                                      f"to {FALLBACK}, marked, until it works again")
        fallback_failure = self._post(fallback, (_refused_marker(failure.status) + part)[:DISCORD_MAX_MESSAGE_CHARS])
        if fallback_failure is None:
            self.parked.clear()
        return fallback_failure

    def _reroute(self, kind, asset, text):
        """Send a kind or asset the table can't route to health, marked, and warn once per route. Critical keeps its
        kind: without a channel it's saved, never sent to health"""
        if kind == CRITICAL or resolve(self.table, kind, asset).known:
            return kind, asset, text
        self.problems.failed(("unrouted", kind, asset), f"No Discord route for kind {kind!r}, asset {asset!r} in "
                                                        f"{self.environment!r}. Sent to health instead")
        return "health", None, f"[no route: {kind}/{asset}] {text}"

    def _url(self, kind, asset) -> str | None:
        """Return where the bot posts the kind's messages, or None when its channel or the token isn't set"""
        channel = resolve(self.table, kind, asset).channel_id
        if not (channel and self.token):
            return None
        return f"{DISCORD_API_BASE}/channels/{channel}/messages"

    def _post(self, url, part) -> PostFailure | None:
        """Post one part as the bot; an outage or recovery is logged once"""
        failure = post_message(self.http_post, url, part, headers={"Authorization": f"Bot {self.token}"},
                               timeout=DISCORD_TIMEOUT_SECONDS, max_retry_seconds=DISCORD_MAX_RETRY_SECONDS,
                               sleep=self.sleep)
        if failure is None:
            self.problems.recovered(OUTAGE, "Discord posting works again")
        elif failure.outage:
            self.problems.failed(OUTAGE, f"Discord posting failed ({failure}). Messages are saved for resending "
                                         "until it works again")
        return failure

    def _retry_failed(self):
        """Resend saved parts; see retry_failed"""
        if self.failed_log is None or not self.token:
            return 0
        skipped = self.parked | self.posted
        waiting = sorted((entry for entry in self.failed_log.pending() if entry.id not in skipped),
                         key=lambda entry: (entry.kind != CRITICAL, entry.failed_at))
        attempted, resent = 0, 0
        for entry in waiting:
            if attempted >= NOTIFY_RETRY_BATCH:
                break
            kind, asset, text = self._reroute(entry.kind, entry.asset, _delay_marker(entry.failed_at) + entry.message)
            url = self._url(kind, asset)
            if url is None:
                continue
            attempted += 1
            failure = self._deliver(kind, url, text[:DISCORD_MAX_MESSAGE_CHARS])
            if failure is None:
                self._mark_sent(entry.id)
                routine_log.info(f"Discord {kind} resent: {text}")
                resent += 1
            elif failure.outage:
                break
            elif kind == CRITICAL:
                self.parked.add(entry.id)
            else:
                self.failed_log.mark_dropped(entry.id, str(failure))
                health_log.warning(f"Discord refused a saved {kind} message ({failure}); dropped: {text}")
        return resent

    def _mark_sent(self, message_id):
        """Record a resent part as sent; one whose mark can't be written is remembered, so it's never posted twice"""
        try:
            self.failed_log.mark_sent(message_id)
        except OSError as error:
            self.posted.add(message_id)
            health_log.error(f"Couldn't mark a resent Discord part sent ({type(error).__name__}: {error}); part "
                             f"{message_id} won't be posted again until a restart")

    def _report_failed(self):
        """Summarize and rotate; see report_failed"""
        if self.failed_log is None:
            return 0
        rotation = self.failed_log.rotate(self.clock().astimezone(ZoneInfo(MARKET_TIME_ZONE)).date(),
                                          carry=(CRITICAL,), sent=self.posted)
        if rotation is None:
            return 0
        lines = []
        if rotation.unsent:
            lines.append(f"{len(rotation.unsent)} Discord messages couldn't be delivered today; they're in "
                         f"{rotation.path.name}.")
        if rotation.carried:
            lines.append(f"Critical Discord messages still waiting: {len(rotation.carried)}; they're resent until "
                         "they go out.")
        if not lines:
            return 0
        text = f"{' '.join(lines)} {DISCORD_MENTION}"
        url = self._url(CRITICAL, None)
        failure = self._deliver(CRITICAL, url, text) if url else None
        if url is None or failure:
            self.failed_log.save(CRITICAL, None, [text], self.clock(), origin=REPORT)
            health_log.warning(f"Failed-message report not delivered ({failure or 'no channel or token'}); saved "
                               f"for resending: {text}")
        return len(rotation.unsent)
