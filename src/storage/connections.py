"""
connections.py
Connect to the database and shared helpers for every storage file
"""

#Standard Library
import os

#Third Party Libraries
import pandas as pd
import pyodbc

#Local Imports
import credentials
from logger import db_log

DATABASE_SETTINGS = ("DB_SERVER", "DB_NAME", "DB_USER", "DB_TRUST_SERVER_CERT")
TRUST_SERVER_CERT_VALUES = ("yes", "no")

class DatabaseNotConfigured(Exception):
    """Raised by get_connection when a database setting is missing, blank or not a value it can use"""

CONNECT_ERRORS = (pyodbc.Error, credentials.MissingSecret, DatabaseNotConfigured)

def is_connection_error(e) -> bool:
    """Check whether a database error means the connection is gone or unusable (link failure, timeout, driver)

    Errors about the data itself (too long, a CHECK, a duplicate) return False.

    Parameters:
        e (pyodbc.Error): The caught database error

    Returns:
        True if the connection failed
    """
    return isinstance(e, (pyodbc.OperationalError, pyodbc.InterfaceError))

def is_duplicate_error(e):
    """Check whether a database error is a UNIQUE violation

    Matches SQL Server errors 2627 (UNIQUE constraint) and 2601 (unique index) only,
    so foreign key, CHECK and NULL errors aren't mistaken for duplicates.

    Parameters:
        e (pyodbc.Error): The caught database error

    Returns:
        True if the error is a duplicate
    """
    error_message = str(e)
    ssms_error_numbers = ["(2627)", "(2601)"]
    if any(number in error_message for number in ssms_error_numbers):
        return True
    return False

def rollback_quietly(conn, what: str):
    """Undo an unfinished transaction; a connection that's already gone can't, and that's logged, not raised

    Parameters:
        conn (Connection): The connection the transaction was on
        what (str): What was being saved, for the log line, e.g. "a signal save"
    """
    try:
        conn.rollback()
    except pyodbc.Error as error:
        db_log.warning(f"Couldn't roll back {what}: {error}")

def to_db_time(value):
    """Return a timestamp as naive UTC for a DATETIME2 column

    pyodbc drops the timezone and stores the clock reading as-is, so a New York time
    would be saved as if it were UTC. Converting first prevents that.

    Parameters:
        value (datetime | Timestamp | None): A timezone-aware time

    Returns:
        A naive UTC datetime, or None if value is None

    Raises:
        TypeError if value has no timezone (it can't be converted safely)
    """
    if value is None:
        return None
    return pd.Timestamp(value).tz_convert("UTC").tz_localize(None).to_pydatetime()

def _brace(value: str) -> str:
    """Wrap an ODBC value in braces so ; and } inside it stay part of the value"""
    return "{" + value.replace("}", "}}") + "}"

def _setting(environ, name: str) -> str:
    """Return one setting trimmed, empty when it's missing"""
    return (environ.get(name) or "").strip()

def database_setting_problems(environ=os.environ) -> list:
    """Return what's wrong with the DB_* settings: the one rule startup reports and get_connection refuses on

    Parameters:
        environ (dict): os.environ or a fake

    Returns:
        One readable problem per missing or blank setting, then one for a DB_TRUST_SERVER_CERT that isn't yes / no
        (any case); empty when the database can be reached as far as the settings go
    """
    problems = [f"{name} is missing or blank in the settings file; the database can't be reached until it's set"
                for name in DATABASE_SETTINGS if not _setting(environ, name)]
    trust = _setting(environ, "DB_TRUST_SERVER_CERT")
    if trust and trust.lower() not in TRUST_SERVER_CERT_VALUES:
        problems.append(f"DB_TRUST_SERVER_CERT {trust!r} isn't one of {list(TRUST_SERVER_CERT_VALUES)}; the database "
                        "can't be reached until it's fixed")
    return problems

def get_connection():
    """Open a database connection from the DB_* settings in the settings file and DB_PASSWORD from credentials

    DB_TRUST_SERVER_CERT is yes locally and no on Azure. Every other value is braced, so a ; or } inside one can't
    add connection keywords. The caller closes the connection at the end of the cycle.

    Returns:
        An open pyodbc connection (autocommit off)

    Raises:
        credentials.MissingSecret if DB_PASSWORD isn't in the secret store (nothing is tried)
        DatabaseNotConfigured if a DB_* setting is missing, blank or unusable (nothing is tried)
        pyodbc.Error if the connection fails (logged first)
    """
    password = credentials.require("DB_PASSWORD")
    problems = database_setting_problems()
    if problems:
        raise DatabaseNotConfigured(problems[0])
    server, database = _setting(os.environ, "DB_SERVER"), _setting(os.environ, "DB_NAME")

    try:
        conn = pyodbc.connect(
            "DRIVER={ODBC Driver 18 for SQL Server};"
            f"SERVER={_brace(server)};"
            f"DATABASE={_brace(database)};"
            f"UID={_brace(_setting(os.environ, 'DB_USER'))};"
            f"PWD={_brace(password)};"
            "Encrypt=yes;"
            f"TrustServerCertificate={_setting(os.environ, 'DB_TRUST_SERVER_CERT').lower()};"
        )
        db_log.debug(f"Connected to {database} on {server}")
    except pyodbc.Error as e:
        db_log.error(f"Failure to connect {database} on {server}. Message: {e}")
        raise
    return conn
