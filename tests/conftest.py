import pytest


@pytest.fixture(autouse=True)
def _only_listed_sources(monkeypatch):
    """Tests hit only the sources they list: the free keyless job sites and the
    company directory (both on by default for real use) are off unless a test
    turns them on."""
    from jobhunt import pipeline, sources
    monkeypatch.setattr(sources, "KEYLESS_ON_BY_DEFAULT", False)
    monkeypatch.setattr(pipeline, "DIRECTORY_ON_BY_DEFAULT", False)
