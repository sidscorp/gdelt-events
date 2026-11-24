"""Facet scans return a complete payload or fail loudly (#73)."""
from pathlib import Path
import sys

import duckdb
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from routes.api_feed import _query_gal_facets  # noqa: E402


def fixture_connection():
    con = duckdb.connect(":memory:")
    con.execute("CREATE TABLE gal (language VARCHAR, outlet_name VARCHAR)")
    con.execute("INSERT INTO gal SELECT 'en', 'Example Outlet' FROM range(1000)")
    return con


def test_facets_query_returns_language_outlet_and_total():
    con = fixture_connection()
    try:
        data = _query_gal_facets(con)
    finally:
        con.close()
    assert data == {
        "languages": [{"code": "en", "name": "English", "count": 1000}],
        "top_outlets": [{"name": "Example Outlet", "count": 1000}],
        "total": 1000,
    }


def test_memory_failure_cannot_return_partial_facets():
    real = fixture_connection()
    memory_error = getattr(duckdb, "OutOfMemoryException", duckdb.Error)

    class FailOnOutlets:
        calls = 0

        def execute(self, sql):
            self.calls += 1
            if self.calls == 2:
                raise memory_error("deliberate test memory ceiling")
            return real.execute(sql)

    with pytest.raises(memory_error, match="deliberate test memory ceiling"):
        _query_gal_facets(FailOnOutlets())
    real.close()
