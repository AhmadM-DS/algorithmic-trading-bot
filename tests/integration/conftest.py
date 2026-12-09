"""
conftest.py
Integration test setup: rebuilds noctis_test from the migrations before the tests run.
"""

#Standard Library
import os
from pathlib import Path

#Third Party Libraries
import pyodbc
import pytest

SQL_DIR = Path(__file__).parent.parent.parent / "sql"
BUILD_FILES = [SQL_DIR / "migrations" / "001_initial_schema.sql",
               SQL_DIR / "migrations" / "002_roles.sql",
               SQL_DIR / "migrations" / "003_ticker_fill_override.sql",
               SQL_DIR / "migrations" / "004_strategy_mode.sql",
               SQL_DIR / "migrations" / "005_risk_decisions.sql",
               SQL_DIR / "migrations" / "006_order_legs.sql",
               SQL_DIR / "migrations" / "007_order_exit_reason.sql",
               SQL_DIR / "migrations" / "008_risk_snapshot_columns.sql",
               SQL_DIR / "migrations" / "009_order_reviews.sql",
               SQL_DIR / "migrations" / "010_claude_reader.sql",
               SQL_DIR / "migrations" / "011_eod_audit.sql",
               SQL_DIR / "migrations" / "012_monitoring.sql",
               SQL_DIR / "migrations" / "013_eod_position_open.sql",
               SQL_DIR / "migrations" / "014_feature_version.sql",
               SQL_DIR / "migrations" / "015_model_slot_labels.sql",
               SQL_DIR / "migrations" / "016_reader_hides_pnl_feature.sql",
               SQL_DIR / "migrations" / "017_bot_events_process.sql",
               SQL_DIR / "migrations" / "018_label_exit.sql",
               SQL_DIR / "migrations" / "019_watchlist_runs.sql",
               SQL_DIR / "views.sql"]

# Never read from .env: this database gets dropped on every run.
TEST_DB = "noctis_test"
TEST_SERVER = os.environ.get("TEST_DB_SERVER", r"localhost\SQLEXPRESS")
TEST_BOT_USER = "test_bot"
TEST_READER_USER = "test_claude_reader"

def split_batches(sql_text):
    """Read a sql file and split where 'GO' is found to avoid conflictions"""
    batches = []
    current = []
    for line in sql_text.splitlines():
        if line.strip().upper() == "GO":
            batch = "\n".join(current)
            if batch.strip():
                batches.append(batch)
            current = []
        else:
            current.append(line)
    batch = "\n".join(current)
    if batch.strip():
        batches.append(batch)
    return batches

def admin_connect(database, autocommit):
    """Connect as the Windows user (admin on the local server)"""
    return pyodbc.connect(
        "DRIVER={ODBC Driver 18 for SQL Server};"
        f"SERVER={TEST_SERVER};"
        f"DATABASE={database};"
        "Trusted_Connection=yes;"
        "Encrypt=yes;"
        "TrustServerCertificate=yes;",
        autocommit=autocommit,
    )

def run_batch(cursor, batch):
    cursor.execute(batch)
    # pyodbc only raises an error from a later statement in the batch once its result is read
    while cursor.nextset():
        pass

@pytest.fixture(scope="session")
def test_db():
    """Drop and rebuild noctis_test once per pytest run"""
    master = admin_connect("master", autocommit=True)
    cursor = master.cursor()
    run_batch(cursor, f"""
        IF DB_ID('{TEST_DB}') IS NOT NULL
        BEGIN
            ALTER DATABASE {TEST_DB} SET SINGLE_USER WITH ROLLBACK IMMEDIATE;
            DROP DATABASE {TEST_DB};
        END""")
    run_batch(cursor, f"CREATE DATABASE {TEST_DB};")
    master.close()

    conn = admin_connect(TEST_DB, autocommit=True)
    cursor = conn.cursor()
    for path in BUILD_FILES:
        for batch in split_batches(path.read_text()):
            run_batch(cursor, batch)
    run_batch(cursor, f"CREATE USER {TEST_BOT_USER} WITHOUT LOGIN;")
    run_batch(cursor, f"ALTER ROLE bot_role ADD MEMBER {TEST_BOT_USER};")
    run_batch(cursor, f"CREATE USER {TEST_READER_USER} WITHOUT LOGIN;")
    run_batch(cursor, f"ALTER ROLE claude_reader_role ADD MEMBER {TEST_READER_USER};")
    conn.close()
    yield TEST_DB

@pytest.fixture
def bot_conn(test_db):
    """A connection that runs as a bot_role member; every change is rolled back after the test"""
    conn = admin_connect(test_db, autocommit=False)
    conn.execute(f"EXECUTE AS USER = '{TEST_BOT_USER}';")
    yield conn
    conn.rollback()
    conn.execute("REVERT;")
    conn.close()

@pytest.fixture
def bot_connect(test_db):
    """Return a function that opens a new bot_role connection, for code that opens and closes its own; the test
    must never commit through one; each is rolled back and closed after the test"""
    opened = []

    def connect():
        conn = admin_connect(test_db, autocommit=False)
        conn.execute(f"EXECUTE AS USER = '{TEST_BOT_USER}';")
        opened.append(conn)
        return conn

    yield connect
    for conn in opened:
        try:
            conn.rollback()
            conn.execute("REVERT;")
            conn.close()
        except pyodbc.Error:
            pass

@pytest.fixture
def admin_conn(test_db):
    """A connection as the Windows admin, for reading the database's own permission records"""
    conn = admin_connect(test_db, autocommit=False)
    yield conn
    conn.rollback()
    conn.close()

@pytest.fixture
def reader_conn(test_db):
    """A connection that runs as a claude_reader_role member; every change is rolled back after the test"""
    conn = admin_connect(test_db, autocommit=False)
    conn.execute(f"EXECUTE AS USER = '{TEST_READER_USER}';")
    yield conn
    conn.rollback()
    conn.execute("REVERT;")
    conn.close()
