"""
test_schema_file.py
Integration test that sql/schema.sql, the one-file build in the README, has every table and column the migrations
build
"""

#Standard Library
import re
from pathlib import Path

SCHEMA = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"
TABLE = re.compile(r"CREATE TABLE (\w+)\s*\((.*?)\n\);", re.S)
COLUMN = re.compile(r"^\s+\[?(\w+)\]?\s+[A-Z]", re.M)

def schema_file_columns() -> set:
    """Return (table, column) for each column sql/schema.sql creates"""
    found = set()
    for table, body in TABLE.findall(SCHEMA.read_text(encoding="utf-8")):
        found |= {(table, column) for column in COLUMN.findall(body) if column.upper() != "CONSTRAINT"}
    return found

def test_schema_file_has_every_column_the_migrations_build(admin_conn):
    """Keep sql/schema.sql in step with the migrations: a column only a migration adds breaks a database built from
    the file"""
    cursor = admin_conn.cursor()
    cursor.execute("SELECT c.TABLE_NAME, c.COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS c "
                   "JOIN INFORMATION_SCHEMA.TABLES t "
                   "ON t.TABLE_NAME = c.TABLE_NAME AND t.TABLE_SCHEMA = c.TABLE_SCHEMA "
                   "WHERE t.TABLE_TYPE = 'BASE TABLE' AND c.TABLE_SCHEMA = 'dbo'")
    built = {(table, column) for table, column in cursor.fetchall()}

    assert sorted(built - schema_file_columns()) == []
