"""
constants.py
Global constants for the trading bot.
"""

#Standard Library
import os

DEFAULT_FILTERS = {
    "price_min": 2,
    "price_max": 20,
    "change_min": 10,
    "relative_volume_min": 5,
    "float_min": 1_000_000,
    "float_max": 10_000_000,
}
DEFAULT_PROFIT_TARGET = 0.10
DEFAULT_LOSS_LIMIT = -0.05
DEFAULT_LOOKBACK_DAYS = 300
PER_TRADE_PROFIT_TARGET_PCT = 0.05
PER_TRADE_STOP_LOSS_PCT = 0.05
RISK_FRACTION = 0.25
INITIAL_CAPITAL = 10000
TRADING_INTERVAL = 15
RELATIVE_VOLUME_LOOKBACK_DAYS = 10
RELATIVE_VOLUME_INTERVAL = "5m"
FMP_TIMEOUT_SECONDS = 10
YFINANCE_TIMEOUT_SECONDS = 10
YFINANCE_INFO_SECONDS = 120
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 2
MAX_TICKERS = 20
#Temporarily in constants.py until system logging is finished
UNATTENDED_UPGRADES_LOG_PATH = "/var/log/unattended-upgrades/unattended-upgrades.log"

DISCORD_MENTION = "<@375084779256676353>"
DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_MAX_MESSAGE_CHARS = 2000
DISCORD_TIMEOUT_SECONDS = 5
DISCORD_MAX_RETRY_SECONDS = 5
NOTIFY_RETRY_BATCH = 10
NOTIFY_FAILED_REPORT_TIME = "16:30"
MARKET_TIME_ZONE = "America/New_York"
PROCESSES = ("bot", "fill_stream")
HEALTH_DISK_PATH = os.path.abspath(os.sep)
HEALTH_ROLLUP_TIME = "02:00"
HEALTH_RAW_DAYS = 14
DB_FULL_ALERT_PCT = 80
DB_FULL_CLEAR_PCT = 75
HEALTH_QUERY_SECONDS = 10
ORDERS_PROBE_SECONDS = 5
ORDERS_PROBE_MAX_SECONDS = 15
DIGEST_MINUTES = 60
SUMMARY_LATEST_TIME = "18:00"
WATCHDOG_START = "09:00"
WATCHDOG_END = "16:30"
WATCHDOG_STALE_MINUTES = 5
# Channel IDs (Discord → right-click a channel → Copy Channel ID) as quoted strings; None until the channel exists.
# None sends critical through DISCORD_CRITICAL_HOOK and only logs the rest. "*" catches every kind not listed.
DISCORD_ROUTES = {
    "live": {
        "critical": "1576060282940424302",
        "audit": "1576060303244791828",
        "health": "1576060338233671843",
        "routine": "1576060365312237719",
        "trades": {"day": "1576060480819036320",
                   "swing": "1576060716912345098",
                   "options": "1576060911100371065"},
        "shadowing": {"day": "1576060509294174228",
                      "swing": "1576060781647368373",
                      "options": "1576060979559661708"},
        "summary_trades": {"day": "1576060542408327249",
                           "swing": "1576060814480249015",
                           "options": "1576061133901533194"},
        "summary_shadow": {"day": "1576060575895785613",
                           "swing": "1576060846847823882",
                           "options": "1576061170094186496"},
    },
    "paper": {
        "critical": "1576061283105644585",
        "audit": "1576061302470606978",
        "health": "1576061320195870781",
        "routine": "1576061337862152374",
        "trades": {"day": "1576061399237394582",
                   "swing": "1576061639193788596",
                   "options": "1576061798988382269"},
        "shadowing": {"day": "1576061421542969466",
                      "swing": "1576061679739863072",
                      "options": "1576061827169910897"},
        "summary_trades": {"day": "1576061444682944577",
                           "swing": "1576061717509574807",
                           "options": "1576061852063109240"},
        "summary_shadow": {"day": "1576061483207499908",
                           "swing": "1576061762917241052",
                           "options": "1576061888150904882"},
    },
    "dev": {
        "critical": "1576060229752332288",
        "*": "1576060248127447131",
    },
}
MARKET_OPEN_TIME = "09:30"
MARKET_CLOSE_TIME = "16:00"
CLOSING_STATUS_TIME = "16:01"

MAX_CALLS = 180
ALPACA_PAGE_ROWS = 10_000
WINDOW_SECONDS = 60
RATE_LIMIT_ALERT_THRESHOLD = 20
RATE_LIMIT_ALERT_COOLDOWN_SECONDS = 300
ALPACA_TIMEOUT_SECONDS = 10
ORDER_RETRY_WAITS = [1, 2, 4]
STUCK_ORDER_SECONDS = 60
TIME_IN_FORCE = {"day": "day", "swing": "gtc"}
UNKNOWN_ORDER_WAIT_SECONDS = 180
CATCH_UP_SECONDS = 60
CATCH_UP_MARGIN_SECONDS = 300
ACTIVITY_PAGE_SIZE = 100
CYCLE_SECONDS = 60
BUY_ORDER = "strategy_priority"
STRATEGY_PRIORITY = []
PREMARKET_JOB_TIME = "09:00"
OVERRUN_ALERT_COUNT = 3
CALENDAR_MARGIN_DAYS = 10
CALENDAR_DAYS_AHEAD = 40
SHUTDOWN_POLL_SECONDS = 1
FORCE_STOP_AFTER_SECONDS = 30
ENVIRONMENT_FILES = {"dev": ".env.dev", "test": ".env.test", "prod": ".env"}
ENVIRONMENT_VARIABLE = "NOCTIS_ENV"
DEFAULT_ENVIRONMENT = "dev"
DEV_DB_SERVERS = ["localhost\\SQLEXPRESS"]
SECRET_RETRY_SECONDS = 60
REFUSED_EXIT_CODE = 78
REFUSAL_SECRETS_SOURCE = "keyring"
MIN_MASK_CHARS = 6

MARKET_DATA_PLAN = "delayed"
MARKET_DATA_PROFILES = {
    "delayed": {"feed": "sip", "lag_minutes": 15, "min_time_frame_minutes": 15, "price_feed": "iex",
                "max_price_age_seconds": 120, "data_max_calls": 180},
    "live": {"feed": "sip", "lag_minutes": 0,  "min_time_frame_minutes": 1, "price_feed": "sip",
             "max_price_age_seconds": 60, "data_max_calls": 9000},
}
PRICE_ADJUSTMENT = "split"
SEED_TOLERANCE = 0.01
ENABLED_HOLDING_TYPES = ["day"]
ENABLED_ASSET_CLASSES = ["stock"]


DATA_HEALTH_SAVE = "failures"
DATA_HEALTH_THRESHOLDS = {
    "max_missing_candles": 2,
    "stale_after_candles": 1,
    "max_zero_volume": 0,
}

MIN_TRADES_FOR_POPULAR = 3
SCREENER_SOURCE = "biggest-gainers"
SCREENER_VERSION = "1.0.0"
SCREEN_RUN_MINUTES = (0, 15)
SCREEN_RETRY_MINUTES = 15
SCREENER_MAX_SECONDS = 30
SCREEN_FAILED_SHARE_ALERT = 0.5

RISK_PARAMETERS = {
    "position_fraction": {"provider": "static", "value": 0.20, "min": 0.05, "max": 0.25, "max_daily_change": 0.05},
    "drawdown_limit": {"provider": "static", "value": 0.05, "min": 0.04, "max": 0.10, "max_daily_change": 0.01},
    "cooldown_stop_loss": {"provider": "static", "value": 2, "min": 0, "max": 8, "max_daily_change": 2},
    "cooldown_signal": {"provider": "static", "value": 0, "min": 0, "max": 8, "max_daily_change": 2},
    "cooldown_take_profit": {"provider": "static", "value": 0, "min": 0, "max": 8, "max_daily_change": 2},
}
POSITION_SIZER = "fixed_budget"
SHADOW_BUDGET = 250
MAX_LEVERAGE = 1.0
MAX_OPEN_POSITIONS = 10
MAX_POSITIONS_PER_TICKER = 2
MAX_TICKER_FRACTION = 0.15
MAX_ORDER_FRACTION = 0.20
DAILY_HALT_LIMITS = {"day": {"loss": 0.03, "profit": 0.10}}
KILL_SWITCH_FRACTION = 0.05
RISK_EQUITY_CAP = {"PAPER": 1000, "LIVE": None}
LAST_BUY_MINUTES_BEFORE_CLOSE = {"day": 30}
END_OF_DAY_CLOSE_MINUTES = {"day": 10}
CANCEL_WAIT_SECONDS = 10
CLOSING_ALERT_MINUTES = 3
MAX_PRICE_MOVE_OF_STOP = 0.5
RECONCILIATION_WAIT_SECONDS = 300
RECONCILIATION_REPEAT_MINUTES = 60
RECONCILIATION_FAILED_CHECKS = 3
AUDIT_MINUTES_AFTER_CLOSE = 15
AUDIT_CATCH_UP_MAX_DAYS = 30
ACTIVITY_LOOKBACK_DAYS = 5
AUDIT_REPEAT_MINUTES = 60
AUDIT_RETRY_MINUTES = 15
AUDIT_QUIET_MINUTES_BEFORE_CLOSE = 30
CASH_TOLERANCE = 0.01
SKIP_PRIORITY = ("shadow", "entry_model", "strategy_off", "kill_switch", "database_write_failed", "audit_mismatch",
                 "audit_failure", "drawdown_limit", "daily_halt", "max_leverage", "buying_power", "budget_exhausted",
                 "max_positions", "max_per_ticker", "max_positions_per_ticker", "cooldown", "zero_quantity",
                 "max_order_size", "invalid_exit_prices", "market_closed", "too_late_to_buy", "not_tradable",
                 "open_order", "stale_price", "price_moved", "nothing_to_sell")

ENTRY_MODEL = "pass_all"
LABEL_TIME_FRAME = "1Min"
LABEL_COST_PER_SHARE = 0.01
LABEL_RETRY_DAYS = 3
