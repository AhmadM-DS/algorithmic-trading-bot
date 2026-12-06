"""
fill_stream.py
Start the fill stream process, which records every order event and fill from Alpaca: boot it (environment from
--env dev|test|prod, startup record, the wait for its Alpaca keys), then run the stream
"""

#Standard Library
import sys

#Local Imports
from alpaca_client import create_alpaca_trading_client
from app import Reporter, StopFlag, StreamUpkeep, boot, install_stop_handlers, report_crash, stop_process
from execution import AlpacaBroker
from fills.stream import FillStream
from logger import install_excepthook
from notifications import report_failed, retry_failed, send
from storage.connections import get_connection

PROCESS = "fill_stream"

def main(argv=None):
    install_excepthook()
    try:
        _run(sys.argv[1:] if argv is None else argv)
    except Exception as error:
        report_crash(PROCESS, error)
        raise

def _run(argv: list, *, start=boot, build_trading=create_alpaca_trading_client, stream=FillStream,
         install=install_stop_handlers, record_stop=stop_process):
    """Boot the fill stream (no stop flag, so boot never returns None), then run it for the booted account with its
    minute upkeep (heartbeat, Discord resends and the daily failed-message report) until a stop signal, and record
    the clean stop"""
    booted = start(PROCESS, argv)
    trading_client = build_trading(api_key=booted.api_key, secret_key=booted.secret_key, paper=booted.paper)
    upkeep = StreamUpkeep(health_reader=booted.health_reader, clients=(trading_client,), settings=booted.settings,
                          connect=get_connection, notify=send, retry=retry_failed, report_failed=report_failed)
    stop = StopFlag()
    install(stop)
    fills = stream(AlpacaBroker(trading_client), booted.api_key, booted.secret_key, booted.paper, process=PROCESS)
    reason = fills.run(upkeep=upkeep, stop=stop)
    record_stop(Reporter(), PROCESS, reason)

if __name__ == "__main__":
    main()
