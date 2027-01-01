"""Backups, and running in the background."""
import plistlib
import subprocess
import sys
import zipfile
from datetime import date, timedelta

import pytest

from paperfeed import autostart, backup, db, ingest, settings as settings_file, web


def kept():
    """Everything a backup should bring back, by DOI, as paper numbers could differ."""
    with db.connect() as conn:
        found = {table: sorted(tuple(row) for row in conn.execute(f"SELECT p.doi, p.abstract, t.* FROM {table} t JOIN papers p ON p.id=t.paper_id"))
                 for table in ("ratings", "skipped", "import_queue")}
        found["saved"] = sorted(tuple(row) for row in conn.execute("SELECT doi, title, abstract, authors FROM papers WHERE saved=1"))
    return found


def rate_some(settings):
    client, tab = web.app.test_client(), settings["tabs"][0]["id"]
    with db.connect() as conn:
        ids = [row["id"] for row in conn.execute("SELECT id FROM papers WHERE status='feed' ORDER BY id LIMIT 30")]
    for n, paper_id in enumerate(ids[:20]):
        client.post("/rate", json={"paper": paper_id, "tab": tab, "rating": 1 if n % 3 else -1})
    client.post("/skip", json={"paper": ids[21], "tab": tab, "skipped": True})
    with db.connect() as conn:
        conn.execute("UPDATE papers SET saved=1 WHERE id=?", (ids[22],))
        db.set_meta(conn, "zotero_key", "a-secret")


def start_over():
    db.close_all()
    db.in_use.clear()
    db.create_tables()


def test_a_backup_brings_everything_back(services, settings):
    ingest.run_update()
    rate_some(settings)
    with db.connect() as conn:
        papers = conn.execute("SELECT count(*) FROM papers WHERE status='feed'").fetchone()[0]
    before, tabs, path = kept(), settings_file.load()["tabs"], backup.back_up()
    assert len(before["ratings"]) == 20 and len(before["skipped"]) == len(before["saved"]) == 1
    with zipfile.ZipFile(path) as file:
        assert sorted(file.namelist()) == ["paperfeed.sqlite", "settings.json"]
        assert b"a-secret" not in file.read("paperfeed.sqlite")
    with db.connect() as conn:                          # an accident
        conn.execute("DELETE FROM ratings")
    settings_file.save({**settings, "tabs": []})
    db.close_all()
    source, aside = backup.restore()
    start_over()
    assert source == path and (aside / "paperfeed.sqlite").exists()
    assert kept() == before and settings_file.load()["tabs"] == tabs
    ingest.run_update()                                 # and the other papers are fetched again
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM papers WHERE status='feed'").fetchone()[0] == papers
        assert conn.execute("SELECT count(*) FROM rankings").fetchone()[0]
    assert kept()["ratings"] == before["ratings"]


def test_backups_are_weekly_and_the_oldest_go(services, settings):
    assert backup.if_due() is None                      # nothing rated yet
    ingest.run_update()
    rate_some(settings)
    for weeks in range(1, 13):
        (backup.folder() / f"{date.today() - timedelta(weeks=weeks)}.zip").write_bytes(b"")
    (backup.folder() / "mine.zip").write_bytes(b"")
    assert backup.if_due().stem == str(date.today())
    assert len(backup.backups()) == backup.KEEP and (backup.folder() / "mine.zip").exists()
    assert backup.if_due() is None
    assert "Ratings and settings backed up" in web.app.test_client().get("/settings").data.decode()


def test_a_bad_backup_changes_nothing(services, settings):
    ingest.run_update()
    rate_some(settings)
    before = kept()
    with pytest.raises(FileNotFoundError):
        backup.restore()
    for content in (b"not a zip", b""):
        (backup.folder() / "2026-01-01.zip").write_bytes(content)
        with pytest.raises(zipfile.BadZipFile):
            backup.restore()
    with zipfile.ZipFile(backup.folder() / "2026-01-01.zip", "w") as file:
        file.writestr("other.txt", "")
    with pytest.raises(ValueError):
        backup.restore()
    assert kept() == before and [path.name for path in backup.folder().iterdir()] == ["2026-01-01.zip"]


def test_the_background_app_keeps_itself_up_to_date(services, settings, monkeypatch):
    class Done(Exception):
        pass

    def one_round(seconds):
        waits.append(seconds)
        raise Done

    waits, started = [], []
    monkeypatch.setattr(web.time, "sleep", one_round)
    monkeypatch.setattr(web, "start_update", lambda: started.append(1))
    monkeypatch.setattr(web, "online", lambda: False)
    with pytest.raises(Done):
        web.keep_up()
    assert waits == [60] and not started
    monkeypatch.setattr(web, "online", lambda: True)
    monkeypatch.setitem(web.job, "running", True)       # must not restart the one that is running
    with pytest.raises(Done):
        web.keep_up()
    assert not started
    monkeypatch.setitem(web.job, "running", False)
    with pytest.raises(Done):
        web.keep_up()
    assert started and waits[-1] == web.LOOK_EVERY


def test_autostart_tells_launchd_what_to_run(services, monkeypatch, tmp_path):
    calls, loaded = [], []

    def launchctl(*words):
        calls.append(words[0])
        refused = words[0] == "print" and not loaded or words[0] == "bootstrap" and calls.count("bootstrap") < 3
        if words[0] == "bootstrap" and not refused:
            loaded.append(1)
        return subprocess.CompletedProcess(words, int(refused), "", "busy")

    monkeypatch.setattr(autostart.sys, "platform", "darwin")
    monkeypatch.setattr(autostart, "launchctl", launchctl)
    monkeypatch.setattr(autostart.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(autostart, "agent_file", lambda: tmp_path / "agents" / "local.paperfeed.plist")
    monkeypatch.setattr(autostart, "is_running", lambda port: True)
    with pytest.raises(SystemExit, match="in a terminal"):
        autostart.turn_on(8765)
    monkeypatch.setattr(autostart, "is_running", lambda port: bool(loaded))
    autostart.turn_on(8770)
    told = plistlib.loads(autostart.agent_file().read_bytes())
    assert told["ProgramArguments"] == [sys.executable, "-m", "paperfeed", "--no-browser", "--port", "8770"]
    assert told["EnvironmentVariables"]["PAPERFEED_DATA"] == str(db.data_dir()) and told["RunAtLoad"]
    assert autostart.restart() == 8770 and "kickstart" in calls
    autostart.turn_off()
    assert not autostart.agent_file().exists()
