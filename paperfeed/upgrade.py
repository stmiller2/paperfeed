"""Converting a database from an earlier version. Runs once, when the app starts.

Version 2 made it about five times smaller. For that the original is copied to paperfeed-before-upgrade.sqlite first,
and every paper is compared before the conversion is final. Later versions changed how rankings are made and stored.
Those are dropped, as the update that follows makes them again (web.update_if_due); nothing you entered is touched.
Version 7 made skipping count for one tab. What was skipped before stays hidden in every tab there was.
Version 8 gave tables, columns and settings the names the app uses (rename). It also makes a backup first, and one of the
settings.

An upgrade is a single transaction, so it either completes or changes nothing.
"""
import hashlib
import sqlite3
from collections import Counter

import numpy as np

from paperfeed import db, embed, settings as settings_file
from paperfeed.text import title_code

SETTINGS_BACKUP = "settings-before-upgrade.json"
BACKUP = "paperfeed-before-upgrade.sqlite"
PAGE_SIZE = 4096
ENOUGH = 500                # abstracts to learn common phrases from
PHRASES = 32_000            # bytes; zlib looks back no further


def run():
    path = db.data_dir() / "paperfeed.sqlite"
    if not path.exists():
        return
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if conn.execute("PRAGMA user_version").fetchone()[0] >= db.VERSION or "papers" not in tables:
            free, pages = (conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("freelist_count", "page_count"))
            if free > 0.25 * pages:         # emptied, but kept in the file for new papers
                shrink_file(conn)
            return
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version < 2:
            print("Making the database smaller. This happens once and takes a few seconds.")
        if version < 8:
            back_up(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            rename(conn, tables)
            if version < 6:
                for name in ("rankings", "scores", "reasons", "settled", "resorted"):
                    conn.execute(f"DROP TABLE IF EXISTS {name}")
            skipped = []
            if version < 7 and "skipped" in tables:
                skipped = conn.execute("SELECT paper_id FROM skipped").fetchall()
                conn.execute("DROP TABLE skipped")
            if version < 2:
                convert(conn, tables)
            for statement in statements():
                conn.execute(statement)
            conn.executemany("INSERT INTO skipped VALUES (?,?)", [(paper_id, tab["id"]) for paper_id, in skipped for tab in settings_file.load()["tabs"]])
            if version < 6:
                conn.execute("DELETE FROM meta WHERE key='scales'")
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('stale', '1')")
            conn.execute(f"PRAGMA user_version={db.VERSION}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            db.in_use.pop(db.data_dir(), None)
            raise
        settings_file.save(settings_file.load())        # reading them translated the old names
        if version < 3:
            shrink_file(conn)
    finally:
        conn.close()


def rename(conn, tables):
    """The names from before version 8, for what this version calls ratings, feed, imported and dropped."""
    if "examples" in tables:
        conn.execute("ALTER TABLE examples RENAME TO ratings")
        conn.execute("ALTER TABLE ratings RENAME COLUMN label TO rating")
        for old, new in (("rating", "feed"), ("seed", "import"), ("missed", "seek")):
            conn.execute("UPDATE ratings SET origin=? WHERE origin=?", (new, old))
    if "filter_reason" in [column["name"] for column in conn.execute("PRAGMA table_info(papers)")]:
        conn.execute("ALTER TABLE papers RENAME COLUMN filter_reason TO drop_reason")
        for old, new in (("candidate", "feed"), ("library", "imported"), ("filtered", "dropped")):
            conn.execute("UPDATE papers SET status=? WHERE status=?", (new, old))


def back_up(conn):
    settings = db.data_dir() / "settings.json"
    if settings.exists():
        (db.data_dir() / SETTINGS_BACKUP).write_bytes(settings.read_bytes())
    copy = sqlite3.connect(db.data_dir() / BACKUP)
    try:
        conn.backup(copy)
        same = [each.execute("SELECT count(*), total(label) FROM examples").fetchone() for each in (conn, copy)]
        if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok" or tuple(same[0]) != tuple(same[1]):
            raise RuntimeError("The backup copy of the database is not right, so nothing was changed.")
    finally:
        copy.close()


def statements():
    """The schema as single statements, because executescript would end the transaction."""
    plain = "\n".join(line.split("--")[0] for line in db.SCHEMA.splitlines())
    return [statement.strip() for statement in plain.split(";") if statement.strip()]


def convert(conn, tables):
    renewed = ["papers", "checked", "described"]
    old = {name: conn.execute(f"SELECT * FROM {name}").fetchall() if name in tables else []
           for name in [*renewed, "embeddings", "refs"]}
    for name in [*old, "positions"]:
        conn.execute(f"DROP TABLE IF EXISTS {name}")
    for statement in statements():
        conn.execute(statement)

    phrases = common_phrases([row["abstract"] for row in old["papers"] if row["abstract"]])
    if phrases:
        conn.execute("INSERT INTO dictionary (phrases) VALUES (?)", (phrases,))
    db.load_dictionary(conn)
    fields = old["papers"][0].keys() if old["papers"] else []
    change = {"title_key": lambda row: title_code(row["title"]), "abstract": lambda row: db.pack(row["abstract"])}
    conn.executemany(f"INSERT INTO papers ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})", [
        [change[field](row) if field in change else row[field] for field in fields] for row in old["papers"]])
    text_of = {row["id"]: embed.paper_text(row) for row in old["papers"]}
    settings = settings_file.load()
    model, sha = settings["model"], lambda value: hashlib.sha1(value.encode()).hexdigest()
    conn.executemany("INSERT INTO vectors VALUES (?,?,?)", [
        (row["paper_id"], embed.fingerprint(model, text_of[row["paper_id"]]), embed.shrink(np.frombuffer(row["vector"], dtype=np.float32)))
        for row in old["embeddings"] if row["model"] == model and row["text_hash"] == sha(text_of[row["paper_id"]])])
    described = {row["text_hash"]: row["vector"] for row in old["described"] if row["model"] == model}
    conn.executemany("INSERT OR REPLACE INTO described VALUES (?,?)", [
        (embed.fingerprint(model, tab["description"]), embed.shrink(np.frombuffer(described[sha(tab["description"])], dtype=np.float32)))
        for tab in settings["tabs"] if sha(tab["description"]) in described])
    cited = {}
    for row in old["refs"]:
        cited.setdefault(row["paper_id"], []).append(int(row["ref"][1:]))
    conn.executemany("INSERT INTO citations VALUES (?,?)", [(paper_id, db.pack_works(works)) for paper_id, works in cited.items()])
    conn.executemany("INSERT INTO checked VALUES (?,?,?)", [tuple(row) for row in old["checked"]])
    check(conn, old, cited, fields)


def check(conn, old, cited, fields):
    """Read everything back and compare it with what was there."""
    now = conn.execute("SELECT * FROM papers ORDER BY id").fetchall()
    before = sorted(old["papers"], key=lambda row: row["id"])
    same = len(now) == len(before) and all(
        (db.unpack(new[field]) if field == "abstract" else new[field]) == row[field]
        for new, row in zip(now, before) for field in fields if field != "title_key")
    works = {row["paper_id"]: sorted(db.unpack_works(row["works"]).tolist()) for row in conn.execute("SELECT * FROM citations")}
    if not same or works != {paper_id: sorted(ids) for paper_id, ids in cited.items()}:
        raise RuntimeError("The smaller database did not match the original, so nothing was changed.")


def shrink_file(conn):
    """Give the freed space back. Not possible while another program has the file open; harmless to skip."""
    try:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute(f"PRAGMA page_size={PAGE_SIZE}")
        conn.execute("VACUUM")
    except sqlite3.OperationalError as error:
        print(f"The space is not given back yet ({error}).")


def common_phrases(abstracts):
    """Phrases that recur across the abstracts, the most useful last, where zlib finds them most cheaply."""
    if len(abstracts) < ENOUGH:
        return None
    counts = Counter()
    for abstract in abstracts:
        words = abstract.split(" ")
        for length in range(1, 6):
            counts.update({" ".join(words[i:i + length]) for i in range(len(words) - length + 1)})
    worth = sorted(((count * (len(phrase) - 2), phrase) for phrase, count in counts.items() if count > 3 and len(phrase) > 4), reverse=True)
    chosen, together = [], ""
    for _, phrase in worth:
        if phrase not in together:
            chosen.append(phrase)
            together += f" {phrase}"
        if len(together) > PHRASES:
            break
    return " ".join(reversed(chosen)).encode()[-PHRASES:]


def make_dictionary(conn):
    """For a database that started out empty: once there are enough abstracts, repack them."""
    if conn.execute("SELECT count(*) FROM papers WHERE abstract != x'00'").fetchone()[0] < ENOUGH:
        return
    rows = conn.execute("SELECT id, abstract FROM papers WHERE abstract != x'00'").fetchall()
    conn.execute("INSERT INTO dictionary (phrases) VALUES (?)", (common_phrases([row["abstract"] for row in rows]),))
    db.load_dictionary(conn)
    conn.executemany("UPDATE papers SET abstract=? WHERE id=?", [(db.pack(row["abstract"]), row["id"]) for row in rows])
