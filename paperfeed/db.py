"""SQLite storage. One file in the data folder. Connections are reused, each by one request or thread at a time."""
import atexit
import os
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from pathlib import Path

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY,
    doi TEXT UNIQUE,
    pmid TEXT UNIQUE,
    title TEXT NOT NULL,
    title_key INTEGER NOT NULL,                -- number made from the title, 0 if it is too short to go by; see text.title_code
    abstract PACKED NOT NULL DEFAULT x'00',    -- compressed, x'00' if there is none: write with pack(). Reading unpacks it
    authors TEXT NOT NULL DEFAULT '[]',        -- JSON list of names
    journal TEXT NOT NULL DEFAULT '',
    issns TEXT NOT NULL DEFAULT '',            -- space separated
    category TEXT NOT NULL DEFAULT '',         -- bioRxiv category
    kind TEXT NOT NULL,                        -- 'journal' or 'preprint'
    pubtypes TEXT NOT NULL DEFAULT '',         -- '|' separated, from PubMed
    published TEXT NOT NULL DEFAULT '',        -- publication date, may be partial
    seen_date TEXT NOT NULL,                   -- when the source first listed it
    feed_date TEXT NOT NULL,                   -- date used by the feed's period filter
    sources TEXT NOT NULL DEFAULT '',          -- space separated: pubmed crossref biorxiv query authors import
    status TEXT NOT NULL,                      -- 'feed', 'dropped' or 'imported'
    drop_reason TEXT NOT NULL DEFAULT '',
    published_doi TEXT NOT NULL DEFAULT '',    -- on a preprint: DOI of the journal version
    saved INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS papers_title ON papers(title_key);
CREATE INDEX IF NOT EXISTS papers_feed ON papers(status, feed_date);
CREATE INDEX IF NOT EXISTS papers_published_doi ON papers(published_doi);

CREATE TABLE IF NOT EXISTS vectors (           -- what the text model made of each paper; see embed.shrink
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id),
    made_from BLOB NOT NULL,                   -- fingerprint of the model's name and the text
    vector BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS ratings (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    tab_id TEXT NOT NULL,
    rating INTEGER NOT NULL,                   -- 1 pick, -1 reject
    origin TEXT NOT NULL,                      -- where it was given: 'import', 'feed' (or any page's buttons), or 'seek' (until 2026)
    added TEXT NOT NULL,                       -- older picks count for less
    PRIMARY KEY (paper_id, tab_id)
);
CREATE TABLE IF NOT EXISTS skipped (           -- hidden from a tab without teaching the ranking anything
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    tab_id TEXT NOT NULL,
    PRIMARY KEY (paper_id, tab_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS written_by (        -- papers of the authors you follow, as OpenAlex tells them apart
    author_id TEXT NOT NULL,                   -- such as A5018640288
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    PRIMARY KEY (author_id, paper_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS in_zotero (         -- added there from here, or found there by the Saved page
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id)
);
CREATE TABLE IF NOT EXISTS places (             -- where each paper is on the Map of all papers; see paper_map.settle
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id),
    x REAL NOT NULL,
    y REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS citations (         -- what each paper cites, plus the paper itself; see pack_works
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id),
    works BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS checked (           -- when a paper was last looked up for 'refs' or 'abstract'
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    what TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (paper_id, what)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS rankings (          -- the last ranking, one row per tab, as it is always read and written whole
    tab_id TEXT PRIMARY KEY,
    scores BLOB NOT NULL                      -- every paper's score: see ranking.pack_scores 
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS described (         -- vectors of tab descriptions, so ranking need not load the text model
    made_from BLOB PRIMARY KEY,
    vector BLOB NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dictionary (        -- common phrases that packed abstracts refer to. Without it they cannot be read
    id INTEGER PRIMARY KEY,
    phrases BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS coverage (          -- which dates have been fetched, per journal/category
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    PRIMARY KEY (source, key)
);
CREATE TABLE IF NOT EXISTS asked (             -- when a journal/category was last asked for its latest papers; see ingest.recently_asked
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (source, key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS read_to (           -- how far bioRxiv's list of a day was read for a category; see biorxiv.fetch_day
    day TEXT NOT NULL,
    category TEXT NOT NULL,
    records INTEGER NOT NULL,                  -- how many records the list had, of all categories
    last TEXT NOT NULL,                        -- the last one, or '' if only their number was looked up
    PRIMARY KEY (day, category)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fetches (           -- log used by the health page
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    source TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    found INTEGER NOT NULL DEFAULT 0,
    added INTEGER NOT NULL DEFAULT 0,
    without_abstract INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS import_queue (
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id),
    collection TEXT NOT NULL,
    added TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def data_dir():
    path = Path(os.environ.get("PAPERFEED_DATA", Path.home() / "paperfeed-data"))
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---------- compact storage ----------

VERSION = 8                 # of the schema, kept in the file as user_version. upgrade.py converts earlier ones
dictionaries = {}           # checksum -> phrases, for every data folder opened
in_use = {}                 # data folder -> the phrases its new abstracts are packed with, if it has any yet


NOTHING = b"\0"             # an empty abstract. Python would read an empty value back as None


def pack(value):
    """An abstract as compressed bytes."""
    if not value:
        return NOTHING
    phrases = in_use.get(data_dir())
    packer = zlib.compressobj(9, zlib.DEFLATED, 15, 9, zlib.Z_DEFAULT_STRATEGY, *([phrases] if phrases else []))
    return packer.compress(value.encode()) + packer.flush()


def unpack(value):
    if value == NOTHING:
        return ""
    needs_phrases = value[1] & 32           # as the zlib format says, followed by their checksum
    options = {"zdict": dictionaries[value[2:6]]} if needs_phrases else {}
    return zlib.decompressobj(**options).decompress(value).decode()


sqlite3.register_converter("PACKED", unpack)        # applies to a column selected as it is, not to +abstract


def load_dictionary(conn):
    found = conn.execute("SELECT phrases FROM dictionary ORDER BY id DESC").fetchall()
    for (phrases,) in found:
        dictionaries[zlib.adler32(phrases).to_bytes(4, "big")] = phrases
    in_use[data_dir()] = found[0][0] if found else None


def pack_works(ids):
    """OpenAlex IDs (numbers) as bytes: sorted, five bytes each, all first bytes together, which compresses best."""
    numbers = np.sort(np.array(list(ids), dtype=">i8"))
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    return packer.compress(numbers.view(np.uint8).reshape(-1, 8)[:, 3:].T.tobytes()) + packer.flush()


def unpack_works(value):
    numbers = np.frombuffer(zlib.decompress(value, -15), dtype=np.uint8).reshape(5, -1)
    return 256 ** np.arange(4, -1, -1, dtype=np.int64) @ numbers


# ---------- connections ----------

CACHE_KB = 65_536           # memory each connection may use to keep what it read from the file
idle = {}                   # data folder -> open connections nobody is using, the last one used at the end


@contextmanager
def connect():
    """Commit on success, roll back on error.

    A connection remembers what it read until another one changes the file, so the last one used is used again.
    """
    folder = data_dir()
    try:
        conn = idle.setdefault(folder, []).pop()
    except IndexError:
        conn = open_file(folder)
    try:
        if folder not in in_use and conn.execute("SELECT 1 FROM sqlite_master WHERE name='dictionary'").fetchone():
            load_dictionary(conn)
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        conn.close()
        raise
    idle[folder].append(conn)


def open_file(folder):
    conn = sqlite3.connect(folder / "paperfeed.sqlite", timeout=30, detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA cache_size=-{CACHE_KB}")
    conn.execute("PRAGMA temp_store=MEMORY")            # sort in memory, not in a temporary file
    conn.execute("PRAGMA synchronous=NORMAL")           # waits for the disk now and then, not at every change
    return conn


@atexit.register
def close_all():
    """The last connection to close folds the -wal file back into the database."""
    for conn in [conn for conns in idle.values() for conn in conns] + list(watching.values()):
        conn.close()
    idle.clear()
    watching.clear()


def create_tables():
    from paperfeed import upgrade
    upgrade.run()
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        conn.execute(f"PRAGMA user_version={VERSION}")
        load_dictionary(conn)
        if not in_use[data_dir()]:
            upgrade.make_dictionary(conn)


started = time.time_ns()
watching = {}               # data folder -> a connection that only watches for changes
watch_lock = threading.Lock()


def version():
    """Changes whenever the database or the settings do, also from outside this process. Tells whether something
    remembered still holds."""
    folder = data_dir()
    with watch_lock:
        if folder not in watching:
            watching[folder] = sqlite3.connect(folder / "paperfeed.sqlite", timeout=30, check_same_thread=False)
        changes = watching[folder].execute("PRAGMA data_version").fetchone()[0]     # counts what other connections commit
    settings = folder / "settings.json"
    return f"{started}-{changes}-{settings.stat().st_mtime_ns if settings.exists() else 0}"


def get_meta(conn, key, default=""):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))


def mark_stale(conn, rated=False):
    """Something that affects ranking changed. What was rated is applied as soon as a tab is shown (ranking.refresh).
    Anything else waits for the next Re-rank or update."""
    if not rated or get_meta(conn, "stale", "1") == "0":
        set_meta(conn, "stale", "rated" if rated else "1")
