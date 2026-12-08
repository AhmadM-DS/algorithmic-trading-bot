"""
monitoring
The bot's own health: start a reader once at startup, then save one heartbeat each tick; time each trading cycle;
archive old heartbeats by the hour; work out why a process restarted; send the hourly digests and the daily
summaries; record strategy mode changes
"""

#Local Imports
from monitoring.cycle import CycleReport, CycleStart, start_cycle
from monitoring.digests import (DIGEST_KINDS, asset_of, digest_detail, digest_messages, digest_window,
                                digests_sent, send_digests, sent_until)
from monitoring.heartbeat import beat, rollup
from monitoring.modes import ModeChange, mode_changes, mode_detail, mode_of, record_modes, saved_modes
from monitoring.readers import EmptyReader, HealthReader, HealthReading, start
from monitoring.restarts import RestartReason, read_restart_reason, restart_reason
from monitoring.summaries import (LATE, READY, SUMMARY_KINDS, SummaryFacts, send_summaries, summaries_sent,
                                  summary_day, summary_detail, summary_due, summary_messages)
from storage.health import last_heartbeats
