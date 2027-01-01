"""Weekly backups of what cannot be fetched again: settings, ratings, skips, saved papers and the import queue.

Each is a zip in the data folder's `backups`, with settings.json and a small database that holds only the papers those
refer to. That database is a normal one, so restoring is putting both files in place. The next update collects the rest.
Left out: everything that can be fetched or calculated again, and the key Zotero gave the app, which it asks for anew.
"""
import os
import re
import sqlite3
import tempfile
import zipfile
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from paperfeed import db

EVERY_DAYS = 7
KEEP = 10                   # the older ones are deleted
NAME = re.compile(r"\d{4}-\d\d-\d\d\.zip")
KEPT = ["ratings", "skipped", "import_queue", "in_zotero", "dictionary"]        # tables copied whole


def folder():
    path = db.data_dir() / "backups"
    path.mkdir(exist_ok=True)
    return path


def backups():
    """The backups, the latest last."""
    return sorted(path for path in folder().iterdir() if NAME.fullmatch(path.name))


def last_day():
    """The date of the latest backup, or ''."""
    return backups()[-1].stem if backups() else ""


def if_due():
    """Make a backup when the last one is a week old. Without ratings there is nothing to lose yet, and after an accident
    an empty database must not push out the good backups."""
    last = last_day()
    if last and (date.today() - date.fromisoformat(last)).days < EVERY_DAYS:
        return None
    with db.connect() as conn:
        rated = conn.execute("SELECT 1 FROM ratings").fetchone()
    return back_up() if rated else None


def back_up():
    """Returns the path of the new backup. One made earlier today is replaced."""
    target = folder() / f"{date.today()}.zip"
    with tempfile.TemporaryDirectory(dir=folder()) as scratch:
        copy, packed = Path(scratch) / "paperfeed.sqlite", Path(scratch) / "backup.zip"
        copy_kept(copy)
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as file:
            file.write(copy, copy.name)
            settings = db.data_dir() / "settings.json"
            if settings.exists():
                file.write(settings, settings.name)
        os.replace(packed, target)
    for path in backups()[:-KEEP]:
        path.unlink()
    return target


def copy_kept(path):
    with closing(sqlite3.connect(path, isolation_level=None, uri=True)) as new:
        new.executescript(db.SCHEMA)
        new.execute(f"PRAGMA user_version={db.VERSION}")
        new.execute("ATTACH ? AS live", ((db.data_dir() / "paperfeed.sqlite").resolve().as_uri() + "?mode=ro",))
        new.execute("BEGIN")                # everything is read as it was at one moment
        for table in KEPT:
            copy_rows(new, table)
        copy_rows(new, "papers", """WHERE saved=1 OR id IN (SELECT paper_id FROM live.ratings UNION SELECT paper_id FROM live.skipped
                                    UNION SELECT paper_id FROM live.import_queue)""")
        same = all(new.execute(f"SELECT (SELECT count(*) FROM main.{table}) = (SELECT count(*) FROM live.{table})").fetchone()[0] for table in KEPT)
        new.execute("COMMIT")
        if not same or new.execute("PRAGMA main.quick_check").fetchone()[0] != "ok":
            raise RuntimeError("The backup does not match the database, so it was not kept.")


def copy_rows(new, table, which=""):
    # By name: in a converted database the columns can be in another order
    columns = ", ".join(row[1] for row in new.execute(f"PRAGMA main.table_info({table})"))
    new.execute(f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM live.{table} {which}")


def restore(path=None):
    """Put a backup in place, the latest by default. The app must not be running.

    What was there is moved to backups/replaced-..., not deleted. Returns (the backup, that folder or None).
    """
    if path is None and not backups():
        raise FileNotFoundError(f"There are no backups in {folder()}")
    source = Path(path) if path else backups()[-1]
    with tempfile.TemporaryDirectory(dir=folder()) as scratch:
        scratch = Path(scratch)
        with zipfile.ZipFile(source) as file:
            names = [name for name in ("paperfeed.sqlite", "settings.json") if name in file.namelist()]
            if "paperfeed.sqlite" not in names:
                raise ValueError(f"{source} is not a paperfeed backup")
            for name in names:
                (scratch / name).write_bytes(file.read(name))
        with closing(sqlite3.connect(scratch / "paperfeed.sqlite")) as conn:
            if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError(f"{source} is damaged")
        present = [each for each in (db.data_dir() / name for name in
                   ("paperfeed.sqlite", "paperfeed.sqlite-wal", "paperfeed.sqlite-shm", "settings.json")) if each.exists()]
        aside = folder() / f"replaced-{datetime.now():%Y-%m-%d-%H%M%S}" if present else None
        if aside:
            aside.mkdir()
        for each in present:
            os.replace(each, aside / each.name)
        for name in names:
            os.replace(scratch / name, db.data_dir() / name)
    return source, aside
