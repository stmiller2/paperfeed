-- The database before version 2, for testing paperfeed/upgrade.py
CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY,
    doi TEXT UNIQUE,
    pmid TEXT UNIQUE,
    title TEXT NOT NULL,
    title_key TEXT NOT NULL,
    abstract TEXT NOT NULL DEFAULT '',
    authors TEXT NOT NULL DEFAULT '[]',
    journal TEXT NOT NULL DEFAULT '',
    issns TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    pubtypes TEXT NOT NULL DEFAULT '',
    published TEXT NOT NULL DEFAULT '',
    seen_date TEXT NOT NULL,
    feed_date TEXT NOT NULL,
    sources TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    filter_reason TEXT NOT NULL DEFAULT '',
    published_doi TEXT NOT NULL DEFAULT '',
    saved INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS papers_title ON papers(title_key);
CREATE INDEX IF NOT EXISTS papers_feed ON papers(status, feed_date);
CREATE INDEX IF NOT EXISTS papers_published_doi ON papers(published_doi);

CREATE TABLE IF NOT EXISTS embeddings (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    model TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (paper_id, model)
);
CREATE TABLE IF NOT EXISTS examples (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    tab_id TEXT NOT NULL,
    label INTEGER NOT NULL,
    origin TEXT NOT NULL,
    added TEXT NOT NULL,
    PRIMARY KEY (paper_id, tab_id)
);
CREATE TABLE IF NOT EXISTS skipped (
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id)
);
CREATE TABLE IF NOT EXISTS refs (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    ref TEXT NOT NULL,
    PRIMARY KEY (paper_id, ref)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS checked (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    what TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (paper_id, what)
);
CREATE TABLE IF NOT EXISTS scores (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    tab_id TEXT NOT NULL,
    score REAL NOT NULL,
    nearest_id INTEGER,
    PRIMARY KEY (paper_id, tab_id)
);
CREATE TABLE IF NOT EXISTS settled (
    paper_id INTEGER NOT NULL,
    tab_id TEXT NOT NULL,
    PRIMARY KEY (paper_id, tab_id)
);
CREATE TABLE IF NOT EXISTS resorted (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    tab_id TEXT NOT NULL,
    score REAL NOT NULL,
    PRIMARY KEY (paper_id, tab_id)
);
CREATE TABLE IF NOT EXISTS described (
    text_hash TEXT NOT NULL,
    model TEXT NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (text_hash, model)
);
CREATE TABLE IF NOT EXISTS reasons (
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    tab_id TEXT NOT NULL,
    points TEXT NOT NULL,
    PRIMARY KEY (paper_id, tab_id)
);
CREATE TABLE IF NOT EXISTS coverage (
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    PRIMARY KEY (source, key)
);
CREATE TABLE IF NOT EXISTS fetches (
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
