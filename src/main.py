"""
main.py
Start the trading bot and run it until Ctrl+C or SIGTERM
"""

#Standard Library
import sys

#Local Imports
from alpaca_client import create_alpaca_shd_client, create_alpaca_trading_client
from app import Services, StopFlag, boot, build_strategies, install_stop_handlers, report_crash, run_bot
from config.constants import DEFAULT_FILTERS
from execution import AlpacaBroker
from logger import install_excepthook
from strategies import ALL
from watchlist import screen

PROCESS = "bot"

def main(argv=None):
    """Run the bot; an error that escapes is reported, then raised

    Parameters:
        argv (list | None): The command-line arguments (--env dev|test|prod); None reads sys.argv
    """
    install_excepthook()
    try:
        _run(sys.argv[1:] if argv is None else argv)
    except Exception as error:
        report_crash(PROCESS, error)
        raise

def _run(argv: list, *, start=boot, build_trading=create_alpaca_trading_client, build_data=create_alpaca_shd_client,
         run=run_bot, install=install_stop_handlers, strategy_classes=ALL):
    """Boot the bot, build its clients for the booted account and run it; a stop while waiting for the keys ends here"""
    stop = StopFlag()
    install(stop)
    strategies, problems = build_strategies(strategy_classes)
    booted = start(PROCESS, argv, stop=stop, extra_problems=problems)
    if booted is None:
        return
    trading_client = build_trading(api_key=booted.api_key, secret_key=booted.secret_key, paper=booted.paper)
    data_client = build_data(api_key=booted.api_key, secret_key=booted.secret_key,
                             max_calls=booted.settings.data_max_calls)
    max_seconds = booted.settings.screener_max_seconds
    services = Services(trading_client=trading_client, data_client=data_client, broker=AlpacaBroker(trading_client),
                        strategies=strategies, git_commit=booted.git_commit,
                        trading_mode=booted.env.trading_mode.upper(),
                        screen=lambda: screen(DEFAULT_FILTERS, max_seconds))
    run(services, booted.settings, health_reader=booted.health_reader, stop=stop)

if __name__ == "__main__":
    main()
