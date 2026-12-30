import pytest


@pytest.fixture(autouse=True)
def isolated_reader_store(monkeypatch, tmp_path):
    """No test reads or writes the saved reader copies beside real data."""
    monkeypatch.setenv("GDELT_READER_STORE_DIR", str(tmp_path))
