import pytest


@pytest.fixture(autouse=True)
def _only_listed_sources(monkeypatch):
    """Tests hit only the sources they list: the free keyless job sites and the
    company directory (both on by default for real use) are off unless a test
    turns them on."""
    from jobhunt import pipeline, sources
    monkeypatch.setattr(sources, "KEYLESS_ON_BY_DEFAULT", False)
    monkeypatch.setattr(pipeline, "DIRECTORY_ON_BY_DEFAULT", False)


@pytest.fixture(autouse=True)
def _pinned_clock(monkeypatch):
    """The 90-day posted limit is measured from a fixed day, so fixture dates don't go stale."""
    from datetime import datetime, timezone
    from jobhunt import freshness
    monkeypatch.setattr(freshness, "_now", lambda: datetime(2026, 12, 10, 12, tzinfo=timezone.utc))
