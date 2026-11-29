import pyodbc
import pytest

from storage.connections import is_connection_error, is_duplicate_error, rollback_quietly

def make_error(message):
    return pyodbc.IntegrityError("23000", f"[23000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]{message}")

def test_unique_constraint_is_duplicate():
    e = make_error("Violation of UNIQUE KEY constraint 'uq_tickers_ticker'. (2627) (SQLExecDirectW)")
    assert is_duplicate_error(e)

def test_unique_index_is_duplicate():
    e = make_error("Cannot insert duplicate key row in object 'dbo.x' with unique index 'ix_x'. (2601) (SQLExecDirectW)")
    assert is_duplicate_error(e)

def test_foreign_key_is_not_duplicate():
    e = make_error("The INSERT statement conflicted with the FOREIGN KEY constraint. (547) (SQLExecDirectW)")
    assert not is_duplicate_error(e)

def test_number_in_values_is_not_duplicate():
    e = make_error("Cannot insert the value NULL into column 'x', ticker_id 2627. (515) (SQLExecDirectW)")
    assert not is_duplicate_error(e)

def test_to_db_time_converts_to_naive_utc():
    import pandas as pd
    from storage.connections import to_db_time
    ny_time = pd.Timestamp("2026-11-24 10:00", tz="America/New_York")
    assert to_db_time(ny_time) == pd.Timestamp("2026-11-24 15:00").to_pydatetime()
    assert to_db_time(None) is None

def test_to_db_time_rejects_naive():
    import pandas as pd
    import pytest
    from storage.connections import to_db_time
    with pytest.raises(TypeError):
        to_db_time(pd.Timestamp("2026-11-24 10:00"))

@pytest.mark.parametrize("error, lost", [(pyodbc.OperationalError("08S01", "link failure"), True),
                                         (pyodbc.InterfaceError("IM002", "driver"), True),
                                         (pyodbc.ProgrammingError("42000", "truncated"), False),
                                         (pyodbc.DataError("22001", "too long"), False),
                                         (pyodbc.IntegrityError("23000", "duplicate"), False),
                                         (pyodbc.Error("HY000", "general"), False)])
def test_connection_errors_are_told_apart_from_data_errors(error, lost):
    """Call only a lost or unusable connection a connection error; errors about the data are not"""
    assert is_connection_error(error) is lost

class DeadConnection:
    """A connection whose rollback fails, as it does once the link is gone"""

    def rollback(self):
        raise pyodbc.OperationalError("08S01", "Communication link failure")

def test_rollback_quietly_logs_a_rollback_that_fails_instead_of_raising(caplog):
    """Log a rollback the dead connection refused, naming what was being undone, and carry on"""

    rollback_quietly(DeadConnection(), "a signal save")

    assert "Couldn't roll back a signal save" in caplog.text
