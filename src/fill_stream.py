"""
fill_stream.py
Start the fill stream process, which records every order event and fill from Alpaca
"""

#Standard Library
import os

#Local Imports
from alpaca_client import create_alpaca_trading_client
from app import read_git_commit, report_crash, start_process
from config.settings import load_env_vars
from execution import AlpacaBroker
from fills.stream import FillStream

def main():
    try:
        _run()
    except Exception as error:
        report_crash("fill_stream", error)
        raise

def _run():
    """Build the broker, start the process, then run the stream"""
    trading_mode = load_env_vars()
    api_key = os.environ[f"ALPACA_API_KEY_{trading_mode}"]
    secret_key = os.environ[f"ALPACA_SECRET_KEY_{trading_mode}"]
    paper = trading_mode == "PAPER"
    broker = AlpacaBroker(create_alpaca_trading_client(api_key=api_key, secret_key=secret_key, paper=paper))
    start_process("fill_stream", environment=trading_mode.lower(), token=os.environ.get("DISCORD_BOT_TOKEN"),
                  git_commit=read_git_commit())
    FillStream(broker, api_key, secret_key, paper).run()

if __name__ == "__main__":
    main()
