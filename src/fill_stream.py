"""
fill_stream.py
Start the fill stream process, which records every order event and fill from Alpaca: boot it (environment from
--env dev|test|prod, startup record, the wait for its Alpaca keys), then run the stream
"""

#Standard Library
import sys

#Local Imports
from alpaca_client import create_alpaca_trading_client
from app import boot, report_crash
from execution import AlpacaBroker
from fills.stream import FillStream
from logger import install_excepthook

PROCESS = "fill_stream"

def main(argv=None):
    install_excepthook()
    try:
        _run(sys.argv[1:] if argv is None else argv)
    except Exception as error:
        report_crash(PROCESS, error)
        raise

def _run(argv: list, *, start=boot, build_trading=create_alpaca_trading_client, stream=FillStream):
    """Boot the fill stream (no stop flag, so boot never returns None), then run it for the booted account"""
    booted = start(PROCESS, argv)
    broker = AlpacaBroker(build_trading(api_key=booted.api_key, secret_key=booted.secret_key, paper=booted.paper))
    stream(broker, booted.api_key, booted.secret_key, booted.paper).run()

if __name__ == "__main__":
    main()
