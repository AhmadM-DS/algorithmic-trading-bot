"""
test_claude_read_db.py
Unit tests for Claude's read-only database helper (.claude/tools/read_db.py)
"""

#Standard Library
import importlib.util
import json
from pathlib import Path

#Third Party Libraries
from keyring.errors import KeyringLocked
import pytest

TOOL_PATH = Path(__file__).parent.parent.parent / ".claude" / "tools" / "read_db.py"

READ_QUERIES = ["SELECT ticker FROM tickers",
                "select ticker from tickers",
                "WITH t AS (SELECT ticker FROM tickers) SELECT * FROM t",
                "-- open positions\nSELECT position_id FROM positions",
                "/* note */ SELECT 1",
                "SELECT 1;",
                "SELECT updated_at, exit_reason, executed FROM orders",
                "SELECT 'delete me' AS note",
                "SELECT 'it''s; DROP TABLE x' AS note"]

WRITE_QUERIES = ["INSERT INTO tickers (ticker) VALUES ('X')",
                 "UPDATE tickers SET is_active = 0",
                 "DELETE FROM tickers",
                 "MERGE tickers AS t USING src AS s ON 1 = 0 WHEN MATCHED THEN DELETE;",
                 "TRUNCATE TABLE tickers",
                 "EXEC sp_who",
                 "DROP TABLE tickers",
                 "SELECT 1; DROP TABLE tickers",
                 "SELECT 1; SELECT 2",
                 "SELECT * INTO tickers_copy FROM tickers",
                 "WITH t AS (SELECT 1 AS a) DELETE FROM tickers",
                 "",
                 "-- only a comment"]

DEV_ENTRY = {"server": "localhost\\SQLEXPRESS", "database": "noctis_dev", "user": "claude_reader",
             "trust_server_cert": "yes"}
PASSWORD = "fake-reader-password"

def load_tool():
    """Import read_db.py from .claude/tools, which isn't on the import path"""
    spec = importlib.util.spec_from_file_location("read_db", TOOL_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

class FakeCursor:
    """A cursor holding two columns and three rows"""
    description = [("ticker", str), ("is_active", bool)]

    def __init__(self):
        self.query = None

    def execute(self, query):
        self.query = query

    def fetchmany(self, size):
        return [("AAPL", True), ("MSFT", None), ("SPY", False)][:size]

class FakeConnection:
    """A connection that hands out one FakeCursor and records rollback and close"""

    def __init__(self):
        self.fake_cursor = FakeCursor()
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.fake_cursor

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True

class ReaderKeyring:
    """Stands in for the keyring module: {(service, name): value}, keeps each read, or raises error"""

    def __init__(self, values=None, error=None):
        self.values = dict(values or {})
        self.error = error
        self.reads = []

    def get_password(self, service, name):
        self.reads.append((service, name))
        if self.error is not None:
            raise self.error
        return self.values.get((service, name))

class Connector:
    """Stands in for pyodbc.connect: keeps each connection string and hands out one FakeConnection"""

    def __init__(self):
        self.strings = []
        self.conn = FakeConnection()

    def __call__(self, text, **kwargs):
        self.strings.append(text)
        return self.conn

def write_config(path, data):
    """Save a reader config file for a test"""
    path.write_text(json.dumps(data), encoding="utf-8")
    return path

@pytest.mark.parametrize("query", READ_QUERIES)
def test_is_read_only_accepts_select(query):
    """Accept a SELECT or WITH query, ignoring comments, string values and keyword-like column names"""
    read_db = load_tool()

    allowed = read_db.is_read_only(query)

    assert allowed is True

@pytest.mark.parametrize("query", WRITE_QUERIES)
def test_is_read_only_refuses_everything_else(query):
    """Refuse writes, procedure calls, SELECT INTO, a second statement and empty queries"""
    read_db = load_tool()

    allowed = read_db.is_read_only(query)

    assert allowed is False

def test_load_connection_returns_named_entry(tmp_path):
    """Return the entry for the requested database"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})

    entry = read_db.load_connection(path, "dev")

    assert entry == DEV_ENTRY

def test_load_connection_missing_file_points_to_example(tmp_path):
    """Explain how to create the config file when it's missing"""
    read_db = load_tool()

    with pytest.raises(FileNotFoundError, match="reader.example.json"):
        read_db.load_connection(tmp_path / "reader.local.json", "dev")

def test_load_connection_unknown_name_lists_known_names(tmp_path):
    """Name the databases the file does have when asked for one it doesn't"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})

    with pytest.raises(ValueError, match=r"Unknown database 'prod'\. Expected one of \['dev'\]"):
        read_db.load_connection(path, "prod")

def test_load_connection_missing_key_names_it(tmp_path):
    """Name every setting an entry is missing"""
    read_db = load_tool()
    entry = {key: value for key, value in DEV_ENTRY.items() if key not in ("server", "user")}
    path = write_config(tmp_path / "reader.local.json", {"dev": entry})

    with pytest.raises(ValueError, match=r"'dev' is missing \['server', 'user'\]"):
        read_db.load_connection(path, "dev")

@pytest.mark.parametrize("trust", ["true", "yes;Server=other"])
def test_load_connection_refuses_a_trust_setting_that_is_not_yes_or_no(tmp_path, trust):
    """Refuse a trust_server_cert other than yes / no, the one value that goes into the connection unbraced"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": {**DEV_ENTRY, "trust_server_cert": trust}})

    with pytest.raises(ValueError, match=r"'dev' trust_server_cert .* isn't one of \['yes', 'no'\]"):
        read_db.load_connection(path, "dev")

def test_build_connection_string_uses_entry_settings():
    """Build an encrypted SQL login connection from the entry"""
    read_db = load_tool()

    text = read_db.build_connection_string(DEV_ENTRY, PASSWORD)

    assert "SERVER={localhost\\SQLEXPRESS};" in text
    assert "DATABASE={noctis_dev};" in text
    assert "UID={claude_reader};" in text
    assert "PWD={fake-reader-password};" in text
    assert "Encrypt=yes;" in text
    assert "TrustServerCertificate=yes;" in text

def test_build_connection_string_escapes_password():
    """Keep a password with ; and } in one piece"""
    read_db = load_tool()

    text = read_db.build_connection_string(DEV_ENTRY, "pa}ss;word")

    assert "PWD={pa}}ss;word};" in text

def test_run_query_stops_at_max_rows():
    """Return at most max_rows rows and say that more exist"""
    read_db = load_tool()

    columns, rows, more = read_db.run_query(FakeConnection(), "SELECT ticker, is_active FROM tickers", max_rows=2)

    assert columns == ["ticker", "is_active"]
    assert rows == [("AAPL", True), ("MSFT", None)]
    assert more is True

def test_run_query_reports_no_more_rows():
    """Say no more rows exist when every row fits"""
    read_db = load_tool()

    _, rows, more = read_db.run_query(FakeConnection(), "SELECT ticker, is_active FROM tickers", max_rows=5)

    assert len(rows) == 3
    assert more is False

def test_format_table_lines_up_columns_and_shows_null():
    """Pad each column to its widest value and print None as NULL"""
    read_db = load_tool()

    text = read_db.format_table(["ticker", "is_active"], [("AAPL", True), ("MSFT", None)], more=False)

    assert text.splitlines() == ["ticker | is_active",
                                 "-------+----------",
                                 "AAPL   | True     ",
                                 "MSFT   | NULL     "]

def test_format_table_notes_hidden_rows():
    """Add a last line when rows were left out"""
    read_db = load_tool()

    text = read_db.format_table(["ticker"], [("AAPL",)], more=True)

    assert text.splitlines()[-1] == "(first 1 rows shown; more exist)"

def test_format_table_says_no_rows():
    """Print the header and a note when the query returned nothing"""
    read_db = load_tool()

    text = read_db.format_table(["ticker"], [], more=False)

    assert text.splitlines()[-1] == "(no rows)"

def test_main_refuses_write_without_connecting(capsys):
    """Exit with code 2 before connecting when the query isn't read-only"""
    read_db = load_tool()

    def connect(*args, **kwargs):
        raise AssertionError("main connected for a refused query")

    code = read_db.main(["DELETE FROM tickers"], connect=connect)

    assert code == 2
    assert "Refused" in capsys.readouterr().err

def test_main_prints_table_and_rolls_back(tmp_path, capsys):
    """Print the rows, then roll back and close the connection"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})
    conn = FakeConnection()

    code = read_db.main(["SELECT ticker, is_active FROM tickers", "--config", str(path)],
                        connect=lambda *args, **kwargs: conn, read_password=lambda name: PASSWORD)

    assert code == 0
    assert "SPY" in capsys.readouterr().out
    assert conn.rolled_back and conn.closed

def test_main_never_prints_password(tmp_path, capsys):
    """Keep the password out of the output when the connection fails"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})

    def connect(text, **kwargs):
        raise read_db.pyodbc.Error("28000", f"Login failed using {text}")

    code = read_db.main(["SELECT 1", "--config", str(path)], connect=connect, read_password=lambda name: PASSWORD)

    output = capsys.readouterr()
    assert code == 1
    assert PASSWORD not in output.out + output.err

def test_password_is_read_from_the_reader_keyring_service():
    """Read the password from service noctis-reader, username = the database entry's name"""
    read_db = load_tool()
    backend = ReaderKeyring({("noctis-reader", "dev"): PASSWORD})

    password = read_db.read_password("dev", backend=backend)

    assert (password, backend.reads) == (PASSWORD, [("noctis-reader", "dev")])

def test_main_logs_in_with_the_keyring_password(tmp_path):
    """Connect with the password the keyring holds for the entry"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})
    connect = Connector()

    code = read_db.main(["SELECT 1", "--config", str(path)], connect=connect, read_password=lambda name: PASSWORD)

    assert code == 0
    assert "PWD={fake-reader-password};" in connect.strings[0]

def test_main_reads_the_password_of_the_database_it_was_asked_for(tmp_path):
    """Read the keyring entry named by --db, not always dev"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY, "test": DEV_ENTRY})
    asked = []

    read_db.main(["SELECT 1", "--db", "test", "--config", str(path)], connect=Connector(),
                 read_password=lambda name: asked.append(name) or PASSWORD)

    assert asked == ["test"]

def test_main_with_a_blank_keyring_password_says_how_to_set_it(tmp_path, capsys):
    """Treat an empty keyring password like a missing one: exit 1 before connecting"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})
    connect = Connector()

    code = read_db.main(["SELECT 1", "--config", str(path)], connect=connect, read_password=lambda name: "")

    assert (code, connect.strings) == (1, [])
    assert "scripts/set_secrets.py --reader dev" in capsys.readouterr().err

def test_main_never_prints_a_braced_password(tmp_path, capsys):
    """Keep a password holding } and ; out of the output, in its braced form too, when the connection fails"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})

    def connect(text, **kwargs):
        raise read_db.pyodbc.Error("28000", f"Login failed using {text}")

    read_db.main(["SELECT 1", "--config", str(path)], connect=connect, read_password=lambda name: "pa}ss;word")

    output = capsys.readouterr()
    assert "pa}ss;word" not in output.out + output.err and "pa}}ss;word" not in output.out + output.err

def test_main_without_a_keyring_password_says_how_to_set_it(tmp_path, capsys):
    """Exit with code 1 before connecting, and name the setup command, when the keyring has no password"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})
    connect = Connector()

    code = read_db.main(["SELECT 1", "--config", str(path)], connect=connect, read_password=lambda name: None)

    assert (code, connect.strings) == (1, [])
    assert "scripts/set_secrets.py --reader dev" in capsys.readouterr().err

def test_main_with_an_unreadable_keyring_stops(tmp_path, capsys):
    """Exit with code 1 before connecting, naming the keyring error, when the keyring can't be read"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": DEV_ENTRY})
    connect = Connector()

    def locked(name):
        return read_db.read_password(name, backend=ReaderKeyring(error=KeyringLocked("locked")))

    code = read_db.main(["SELECT 1", "--config", str(path)], connect=connect, read_password=locked)

    assert (code, connect.strings) == (1, [])
    assert "KeyringLocked: locked" in capsys.readouterr().err

def test_password_left_in_the_config_file_is_ignored_with_a_warning(tmp_path, capsys):
    """Use the keyring's password, not one left in reader.local.json, and say to remove it"""
    read_db = load_tool()
    path = write_config(tmp_path / "reader.local.json", {"dev": dict(DEV_ENTRY, password="old-json-password")})
    connect = Connector()

    code = read_db.main(["SELECT 1", "--config", str(path)], connect=connect, read_password=lambda name: PASSWORD)

    output = capsys.readouterr()
    assert code == 0
    assert "old-json-password" not in connect.strings[0]
    assert "old-json-password" not in output.out + output.err
    assert "remove it" in output.err
