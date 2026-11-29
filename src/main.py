"""
main.py
Start the trading bot: build the clients and strategies, start the process, then run until Ctrl+C or SIGTERM
"""

#Standard Library
import os

#Local Imports
from alpaca_client import create_alpaca_shd_client, create_alpaca_trading_client
from app import Services, build_strategies, read_git_commit, report_crash, run_bot, start_process
from config.constants import DEFAULT_FILTERS
from config.settings import load_env_vars
from execution import AlpacaBroker
from screener import get_tickers
from strategies import ALL

def main():
    try:
        _run()
    except Exception as error:
        report_crash("bot", error)
        raise

def _run():
    """Build the clients, strategies and services, then run the bot"""
    trading_mode = load_env_vars()
    api_key = os.environ[f"ALPACA_API_KEY_{trading_mode}"]
    secret_key = os.environ[f"ALPACA_SECRET_KEY_{trading_mode}"]
    trading_client = create_alpaca_trading_client(api_key=api_key, secret_key=secret_key,
                                                  paper=trading_mode == "PAPER")
    data_client = create_alpaca_shd_client(api_key=api_key, secret_key=secret_key)
    strategies, problems = build_strategies(ALL)
    git_commit = read_git_commit()
    settings, health_reader = start_process("bot", environment=trading_mode.lower(),
                                            token=os.environ.get("DISCORD_BOT_TOKEN"), git_commit=git_commit,
                                            extra_problems=problems)
    services = Services(trading_client=trading_client, data_client=data_client, broker=AlpacaBroker(trading_client),
                        strategies=strategies, git_commit=git_commit, trading_mode=trading_mode,
                        screen=lambda: get_tickers(DEFAULT_FILTERS))
    run_bot(services, settings, health_reader=health_reader)

if __name__ == "__main__":
    main()
