import pytest
import requests

from fake_services import CATEGORIES, JOURNALS, Services
from paperfeed import db, ingest, settings as settings_file
from paperfeed.sources import http


@pytest.fixture
def services(monkeypatch, tmp_path):
    fake = Services()
    monkeypatch.setenv("PAPERFEED_DATA", str(tmp_path))
    monkeypatch.setattr(requests, "request", fake.request)
    monkeypatch.setattr(http.session, "request", fake.request)
    monkeypatch.setattr(http.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(ingest, "RECENT", 0)            # so that every update in a test asks again
    monkeypatch.setattr(ingest, "RECENT_HOURS", {})
    db.create_tables()
    return fake


@pytest.fixture
def settings(services):
    values = settings_file.load()
    values["journals"] = [{"name": name, "issns": issns} for name, issns in JOURNALS]
    values["categories"] = CATEGORIES[:2]
    values["tabs"] = [settings_file.new_tab("Project"), settings_file.new_tab("Methods")]
    values["model"] = "word matching"
    settings_file.save(values)
    return values
