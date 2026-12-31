"""Updating: work out which dates are missing, fetch them, merge by DOI, filter, link preprints, embed, rank."""
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from typing import Callable, NamedTuple

from paperfeed import db, embed, ranking, settings as settings_file
from paperfeed.sources import biorxiv, crossref, openalex, pubmed
from paperfeed.sources.http import SourceError, together
from paperfeed.text import clean_date, title_code
from paperfeed.versions import link_versions, other_version

OVERLAP_DAYS = 3        # refetch a few days each time, because sources add records late
OVERLAPS = {"crossref": 1}      # it goes by when a record was made, which is never in the past, so only its own delay counts
RECENT_HOURS = {"authors": 12, "links": 12}     # not asked again this soon. These two lists run a day or more behind
RECENT = 2              # hours, for the other sources. "Refetch recent" asks all the same
CHUNK_DAYS = 7          # progress is saved after each chunk, so an interrupted catch-up resumes
JOURNALS_PER_SEARCH = 30
FETCH_AT_ONCE = 16      # chunks in progress; sources/http.py keeps each service within its own limit
RANK_AFTER = 5          # seconds of waiting for a slow source, before what the others brought is ranked and shown
# From this many bioRxiv categories on, reading what was added to each day's list takes fewer requests than asking for every
# category. After a longer gap than this many days it does not, as the lists hold the other categories and revisions too.
DAILY_CATEGORIES, DAILY_GAP = 6, 3

update_lock = threading.Lock()


class Stop(Exception):
    """Raised by a progress function to abandon the update."""


NON_RESEARCH_TYPES = {"News", "Editorial", "Comment", "Published Erratum", "Retraction Notice", "Biography",
                      "Interview", "Obituary", "Expression of Concern", "Newspaper Article", "Portrait",
                      "Historical Article", "Autobiography", "Bibliography"}
NON_RESEARCH_TITLES = re.compile(
    r"^((author|publisher)('s)? correction|correction\b(?=$|:| to| for)|corrigendum|erratum|retraction\b(?=$|:| of| note)"
    r"|retracted|editorial expression|expression of concern|in this issue|issue information|editorial board"
    r"|table of contents|cover image|obituary|research highlights?)", re.I)
NEWS_DOIS = ("10.1038/d41586-",)       # Nature news and comment


# ---------- filtering ----------

def followed_issns(settings):
    return {issn for journal in settings["journals"] for issn in journal["issns"]}


def by_followed(conn, settings):
    """The papers of authors you follow."""
    return {paper_id for paper_id, in conn.execute("SELECT paper_id FROM written_by WHERE author_id IN (SELECT value FROM json_each(?))",
                                                   (json.dumps(list(settings_file.followed_authors(settings))),))}


def drop_reason(paper, settings, followed=None, by_author=False):
    """Why a paper is dropped, or '' if it belongs. Each tab's own terms are applied in ranking.py.

    by_author: it is by someone you follow, so it is welcome from any journal, comments and editorials included."""
    sources = set(paper["sources"].split())
    if "query" not in sources and not by_author:
        if "biorxiv" in sources:
            if paper["category"] not in settings["categories"]:
                return f"category: {paper['category']}"
        else:
            if (followed or followed_issns(settings)).isdisjoint(paper["issns"].split()):
                return f"journal: {paper['journal']}"
    types = NON_RESEARCH_TYPES & set(paper["pubtypes"].split("|"))
    if types and not by_author:
        return f"type: {sorted(types)[0]}"
    if NON_RESEARCH_TITLES.match(paper["title"]) or (paper["doi"] or "").startswith(NEWS_DOIS) and not by_author:
        return "type: not a research article"
    if paper["abstract"].lower().startswith(("this article has been withdrawn", "this manuscript has been withdrawn")):
        return "type: withdrawn"
    if not paper["abstract"] and paper["authors"] == "[]":
        return "type: no abstract or authors"
    return ""


def restore_wrongly_dropped():
    """Filters now belong to tabs. Restore papers that an earlier version dropped from the whole feed."""
    with db.connect() as conn:
        if conn.execute("""SELECT 1 FROM papers WHERE drop_reason LIKE 'excluded term:%'
                           OR drop_reason LIKE 'required terms:%' LIMIT 1""").fetchone():
            recheck(conn, settings_file.load())


def recheck(conn, settings, paper_ids=None):
    """Re-apply filters. Fetched papers are kept when filtered, so loosening a filter brings them back."""
    if paper_ids is None:
        rows = conn.execute("SELECT * FROM papers WHERE status != 'imported'").fetchall()
    else:
        rows = conn.execute("SELECT * FROM papers WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(list(paper_ids)),)).fetchall()
    followed, authored = followed_issns(settings), by_followed(conn, settings)
    changed = False
    for row in rows:
        reason = drop_reason(row, settings, followed, row["id"] in authored)
        status = "dropped" if reason else "feed"
        if (status, reason) != (row["status"], row["drop_reason"]):
            conn.execute("UPDATE papers SET status=?, drop_reason=? WHERE id=?", (status, reason, row["id"]))
            changed = True
    if changed:
        db.mark_stale(conn)


# ---------- merging ----------

def find_existing(conn, paper):
    for field in ("doi", "pmid"):
        if paper[field]:
            row = conn.execute(f"SELECT * FROM papers WHERE {field}=?", (paper[field],)).fetchone()
            if row:
                return row
    if paper["doi"] and paper["kind"] == "journal":
        row = other_version(conn, paper)
        if row:
            return row
    code = title_code(paper["title"])
    if code and not (paper["doi"] and paper["pmid"]):
        # One side lacks an ID: accept the same title, but never merge a preprint with its journal version.
        for row in conn.execute("SELECT * FROM papers WHERE title_key=? AND kind=?",
                                (code, paper["kind"])):
            if not (row["doi"] and paper["doi"]):
                return row
    return None


def store(conn, paper, late=False):
    """Insert or merge one record. Returns (paper id, whether it is new)."""
    today = date.today().isoformat()
    seen = paper["seen_date"] or today
    row = find_existing(conn, paper)
    if row is None:
        cursor = conn.execute(
            """INSERT INTO papers (doi, pmid, title, title_key, abstract, authors, journal, issns, category, kind,
               pubtypes, published, seen_date, feed_date, sources, status)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (paper["doi"], paper["pmid"], paper["title"], title_code(paper["title"]), db.pack(paper["abstract"]),
             json.dumps(paper["authors"], ensure_ascii=False), paper["journal"], " ".join(paper["issns"]),
             paper["category"], paper["kind"], "|".join(paper["pubtypes"]), paper["published"], seen,
             today if late else seen, paper["source"],
             "imported" if paper["source"] == "import" else "feed"))
        return cursor.lastrowid, True

    merged = dict(row)
    # PubMed text is the most consistent, so it wins; otherwise only fill gaps.
    # bioRxiv's own text of a preprint goes before the one OpenAlex has.
    preferred = paper["source"] in ("pubmed", "query") and row["kind"] == "journal" or paper["source"] == "biorxiv" and row["kind"] == "preprint"
    new = {**paper, "authors": json.dumps(paper["authors"], ensure_ascii=False) if paper["authors"] else "",
           "pubtypes": "|".join(paper["pubtypes"])}
    for field in ("doi", "pmid", "title", "abstract", "authors", "journal", "category", "pubtypes", "published"):
        empty = merged[field] in (None, "", "[]") or (field == "published" and not clean_date(merged[field]))
        if new[field] and (empty or (preferred and field not in ("doi", "pmid"))):
            merged[field] = new[field]
    merged["title_key"] = title_code(merged["title"])
    merged["issns"] = " ".join(sorted(set(row["issns"].split()) | set(paper["issns"])))
    merged["sources"] = " ".join(sorted(set(row["sources"].split()) | {paper["source"]}))
    if row["status"] == "imported" and paper["source"] != "import":
        merged["status"], merged["seen_date"], merged["feed_date"] = "feed", seen, seen
    if merged != dict(row):
        fields = [field for field in merged if field != "id"]
        conn.execute(f"UPDATE papers SET {', '.join(f'{field}=?' for field in fields)} WHERE id=?",
                     [db.pack(merged[field]) if field == "abstract" else merged[field] for field in fields] + [row["id"]])
    return row["id"], False


# ---------- fetching ----------

class Fetched(NamedTuple):
    """What the fetch function of a chunk returns."""
    papers: list
    known: int = 0                              # how many more were listed, but left out because they are here already
    remember: Callable = lambda conn: None      # called when the papers are stored


def recently_asked(conn, source, settings):
    """{key: when} for the keys whose latest papers were asked for so recently that there is no point in doing it again."""
    since = datetime.now() - timedelta(hours=RECENT_HOURS.get(source, RECENT))
    first = str(date.today() - timedelta(days=settings["look_back_days"]))
    # "Refetch recent" sets the end back, so then this no longer holds. Authors have no separate fetch for earlier dates.
    return {row["key"]: row["at"] for row in conn.execute(
        "SELECT a.key, a.at, c.start FROM asked a JOIN coverage c ON c.source=a.source AND c.key=a.key AND c.end >= substr(a.at, 1, 10) WHERE a.source=? AND a.at > ?",
        (source, since.isoformat(timespec="seconds"))) if source != "authors" or row["start"] <= first}


def windows(conn, source, keys, settings):
    """Group keys by the dates they still need: yields (keys, start, end, previous end). None for those recently asked.

    Dates before those already fetched, wanted once "look_back_days" is raised, come last and have no previous end.
    """
    recent, overlap = recently_asked(conn, source, settings), timedelta(days=OVERLAPS.get(source, OVERLAP_DAYS))
    today = date.today()
    first = today - timedelta(days=settings["look_back_days"])
    covered = {row["key"]: row for row in conn.execute("SELECT * FROM coverage WHERE source=?", (source,))}
    groups, earlier = {}, {}
    for key in keys:
        if key not in recent:
            groups.setdefault(covered[key]["end"] if key in covered else "", []).append(key)
        if key in covered and covered[key]["start"] > str(first):
            earlier.setdefault(covered[key]["start"], []).append(key)
    for previous, members in sorted(groups.items()):
        yield members, date.fromisoformat(previous) - overlap if previous else first, today, previous
    for start, members in sorted(earlier.items()):
        yield members, first, date.fromisoformat(start) - timedelta(days=1), ""


def record_coverage(conn, source, keys, start, end):
    conn.executemany("""INSERT INTO coverage VALUES (?,?,?,?) ON CONFLICT(source, key)
                        DO UPDATE SET start=min(start, excluded.start), end=max(end, excluded.end)""",
                     [(source, key, str(start), str(end)) for key in keys])


def plan(source, label, keys, fetch, settings):
    """The chunks of one source still to fetch. Each is one request to the source, or a few. fetch gets the keys, the first
    and last day and the previous end, and returns Fetched.

    Always outwards from what is there already, so that a failure leaves no gap: later dates oldest first, dates before
    those fetched earlier newest first.
    """
    with db.connect() as conn:
        jobs = list(windows(conn, source, keys, settings))
    chunks = []
    for group, (members, start, end, previous) in enumerate(jobs):
        found = []
        while start <= end:
            stop = min(start + timedelta(days=CHUNK_DAYS - 1), end)
            found.append({"source": source, "label": label, "group": (source, tuple(keys), group), "members": members,
                          "start": start, "stop": stop, "previous": previous, "fetch": fetch})
            start = stop + timedelta(days=1)
        chunks += found if end == date.today() else found[::-1]
    return chunks


def plan_authors(settings):
    """Everything by the authors you follow since the look-back began. Asking for all of it each time takes
    few requests, and catches what OpenAlex lists late or first took for someone else's."""
    names, today = settings_file.followed_authors(settings), date.today()
    first = today - timedelta(days=settings["look_back_days"])

    def fetch(ids, start, end, previous):
        batches = [ids[i:i + openalex.AUTHORS_AT_ONCE] for i in range(0, len(ids), openalex.AUTHORS_AT_ONCE)]
        return Fetched([paper for found in together(lambda batch: openalex.papers_by(batch, start, end, settings), batches) for paper in found])

    with db.connect() as conn:
        groups = [(members, previous) for members, _, end, previous in windows(conn, "authors", names, settings) if end == today]
    return [{"source": "authors", "label": "Authors", "group": ("authors", previous), "members": members, "start": first, "stop": today,
             "previous": previous, "fetch": fetch} for members, previous in groups]


def plan_biorxiv(settings):
    """bioRxiv, in one of two ways: category by category, or for all categories what was added to each day's list since the
    last update (see DAILY_CATEGORIES). The second needs to know how far the lists were read, so the first looks that up."""
    today, categories = date.today(), settings["categories"]
    last_days = [today - timedelta(days=n) for n in range(OVERLAP_DAYS, -1, -1)]
    many, looking, lengths = len(categories) >= DAILY_CATEGORIES, threading.Lock(), {}

    def list_lengths():
        """{day: how many records its list has}, looked up once, and before fetching, so that nothing can fall in between."""
        with looking:
            if "found" not in lengths:
                try:
                    lengths["found"] = dict(zip(last_days, together(biorxiv.count_day, last_days)))
                except SourceError:
                    lengths["found"] = {}       # the next update then goes by category again
            return lengths["found"]

    def fetch_category(keys, start, end, previous):
        read = {day: count for day, count in list_lengths().items() if start <= day <= end} if many and end >= last_days[0] else {}
        return Fetched(biorxiv.fetch(keys[0], start, end), 0, lambda conn: note_read(conn, keys, {day: (count, "") for day, count in read.items()}))

    def fetch_day(keys, day, _, previous):
        with db.connect() as conn:
            known = [read_to.get((str(day), key), (0, "")) for key in keys] if str(day) <= previous else [(0, "")]
            here = {doi for doi, in conn.execute("""SELECT doi FROM papers WHERE kind='preprint' AND seen_date=? AND category IN (SELECT value FROM json_each(?))
                                                    AND ' ' || sources || ' ' LIKE '% biorxiv %'""", (str(day), json.dumps(keys)))}
        papers, records, last = biorxiv.fetch_day(day, *min(known))
        papers = [paper for paper in papers if paper["category"] in keys]
        return Fetched(papers, len(here - {paper["doi"] for paper in papers}), lambda conn: note_read(conn, keys, {day: (records, last)}))

    chunks = [chunk for category in categories for chunk in plan("biorxiv", f"bioRxiv {category}", [category], fetch_category, settings)]
    ends = {chunk["members"][0]: chunk["previous"] for chunk in chunks if chunk["previous"] >= str(today - timedelta(days=DAILY_GAP))}
    if len(ends) < DAILY_CATEGORIES:
        return chunks
    previous = min(ends.values())
    start = date.fromisoformat(previous) - timedelta(days=OVERLAP_DAYS)
    days = [start + timedelta(days=n) for n in range((today - start).days + 1)]
    with db.connect() as conn:
        read_to = {(row["day"], row["category"]): (row["records"], row["last"]) for row in conn.execute("SELECT * FROM read_to")}
    if any((str(day), category) not in read_to for day in days if str(day) <= previous for category in ends):
        return chunks
    return [{"source": "biorxiv", "label": "bioRxiv", "group": ("biorxiv", "days"), "members": list(ends), "start": day, "stop": day,
             "previous": previous, "fetch": fetch_day} for day in days] + [chunk for chunk in chunks if chunk["members"][0] not in ends or not chunk["previous"]]


def note_read(conn, categories, days):
    """days: {day: (how many records its list had, the last of them)}"""
    conn.executemany("INSERT OR REPLACE INTO read_to VALUES (?,?,?,?)", [(str(day), category, *read) for day, read in days.items() for category in categories])
    conn.execute("DELETE FROM read_to WHERE day < ?", (str(date.today() - timedelta(days=30)),))


def collect(chunks, settings, progress, while_waiting=lambda: None):
    """Fetch everything planned: all sources at the same time, but stored in the order planned, as merging depends on it.
    while_waiting is called once, if a source keeps the others waiting.

    A failure is logged and leaves that source's later dates for the next update, so that no gap is left behind.
    """
    failed, waited, began = set(), False, datetime.now()
    pool = ThreadPoolExecutor(FETCH_AT_ONCE)
    try:
        waiting = [pool.submit(chunk["fetch"], chunk["members"], chunk["start"], chunk["stop"], chunk["previous"]) for chunk in chunks]
        for done, (chunk, result) in enumerate(zip(chunks, waiting)):
            if chunk["group"] in failed:
                continue
            progress(f"{chunk['label']}: {done + 1} of {len(chunks)}")
            since = time.monotonic()
            while not result.done():            # look up now and then, as a new update may want to take over
                wait([result], timeout=0.5)
                if done and not waited and time.monotonic() - since > RANK_AFTER:
                    waited = True
                    while_waiting()
                progress(f"{chunk['label']}: {done + 1} of {len(chunks)}")
            if not keep(chunk, result, settings, progress, began):
                failed.add(chunk["group"])
                for other, later in zip(chunks, waiting):       # not kept anyway, and the source may need the rest
                    if other["group"] == chunk["group"]:
                        later.cancel()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def keep(chunk, result, settings, progress, began):
    """Store what one chunk brought, and log it. began: when it was asked for. Returns whether it succeeded."""
    source, previous = chunk["source"], chunk["previous"]
    log = {"found": 0, "added": 0, "without_abstract": 0, "error": ""}
    try:
        papers, known, remember = result.result()
    except Exception as error:                  # any failure in one source must not stop the others
        papers, known, log["error"] = [], 0, f"{type(error).__name__}: {error}"[:500]
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")         # reading first and writing later fails if a rating is stored in between
        ids, changes = [], conn.total_changes
        for paper in papers:
            if not paper["title"]:
                continue
            paper_id, is_new = store(conn, paper, late=bool(previous) and paper["seen_date"] < previous)
            ids.append(paper_id)
            conn.executemany("INSERT OR IGNORE INTO written_by VALUES (?,?)", [(author, paper_id) for author in paper.get("by", ())])
            log["added"] += is_new
            log["without_abstract"] += not paper["abstract"]
        log["found"] = len(ids) + known
        if ids:
            recheck(conn, settings, set(ids))
        if conn.total_changes > changes:
            db.mark_stale(conn)
        if not log["error"]:
            remember(conn)
            record_coverage(conn, source, chunk["members"], chunk["start"], chunk["stop"])
            if chunk["stop"] == began.date():
                conn.executemany("INSERT OR REPLACE INTO asked VALUES (?,?,?)", [(source, key, began.isoformat(timespec="seconds")) for key in chunk["members"]])
        conn.execute("""INSERT INTO fetches (at, source, start, end, found, added, without_abstract, error)
                        VALUES (?,?,?,?,?,?,?,?)""",
                     (datetime.now().isoformat(timespec="seconds"), source, str(chunk["start"]), str(chunk["stop"]),
                      log["found"], log["added"], log["without_abstract"], log["error"]))
        fresh = conn.execute("""SELECT title, abstract FROM papers WHERE id IN (SELECT value FROM json_each(?)) AND status='feed'
                                AND id NOT IN (SELECT paper_id FROM vectors)""", (json.dumps(ids),)).fetchall()
    embed.read_ahead(settings["model"], [embed.paper_text(row) for row in fresh])
    if log["error"]:
        progress(f"{chunk['label']} failed: {log['error']}")
    return not log["error"]


def prepare_ranking():
    ranking.warm(score=False)


@contextmanager
def meanwhile(work):
    """Run `work` in the background during the block, and wait for it at the end."""
    thread = threading.Thread(target=work)
    thread.start()
    try:
        yield
    finally:
        thread.join()


def already_here(source, previous):
    """A function that tells which PMIDs need not be fetched from PubMed again: those that arrived with an abstract by the
    previous end. Later ones are fetched all the same, as they are only asked for after "Refetch recent"."""
    def known(pmids):
        with db.connect() as conn:
            return {pmid for pmid, in conn.execute("""SELECT pmid FROM papers WHERE pmid IN (SELECT value FROM json_each(?)) AND abstract != x'00'
                AND seen_date <= ? AND ' ' || sources || ' ' LIKE ?""", (json.dumps(pmids), previous, f"% {source} %"))}
    return known


def journal_key(journal):
    return journal["issns"][0]


def ago(moment):
    minutes = int((datetime.now() - datetime.fromisoformat(moment)).total_seconds() // 60)
    return "just now" if minutes < 1 else f"{minutes} min ago" if minutes < 60 else f"{minutes // 60} h ago"


def run_update(progress=lambda message: None):
    """Returns how many papers it added to the feed. Sources asked a short while ago are left alone: see RECENT."""
    if not update_lock.acquire(blocking=False):
        progress("An update is already running")
        return
    try:
        settings = settings_file.load()
        with db.connect() as conn:              # what health() counts as the last update
            db.set_meta(conn, "update_from", conn.execute("SELECT coalesce(max(id), 0) FROM fetches").fetchone()[0])
            newest = conn.execute("SELECT coalesce(max(id), 0) FROM papers").fetchone()[0]
        journals = {journal_key(journal): journal for journal in settings["journals"]}

        def in_batches(fetch):
            def run(keys, start, end, previous):
                batches = [keys[i:i + JOURNALS_PER_SEARCH] for i in range(0, len(keys), JOURNALS_PER_SEARCH)]
                found = together(lambda batch: fetch([journals[key] for key in batch], start, end, previous), batches)
                return Fetched([paper for papers, _ in found for paper in papers], sum(known for _, known in found))
            return run

        def fetch_journals(batch, start, end, previous):
            return pubmed.fetch(pubmed.journal_term(batch), start, end, settings, already_here("pubmed", previous))

        def fetch_query(keys, start, end, previous):
            papers, known = pubmed.fetch(keys[0], start, end, settings, already_here("query", previous))
            return Fetched([{**paper, "source": "query"} for paper in papers], known)

        pairs = []

        def fetch_links(keys, start, end, previous):
            pairs.extend(biorxiv.fetch_links(start, end))
            return Fetched([])

        chunks = plan("pubmed", "PubMed", journals, in_batches(fetch_journals), settings)
        for query in settings["pubmed_queries"]:
            chunks += plan("query", f"PubMed search \"{query[:40]}\"", [query], fetch_query, settings)
        chunks += plan("crossref", "Crossref", journals, in_batches(
            lambda batch, start, end, previous: (crossref.fetch(batch, start, end, settings), 0)), settings)
        chunks += plan_authors(settings)
        chunks += plan_biorxiv(settings)            # by far the slowest, so the others do not wait for it
        if settings["categories"]:
            chunks += plan("links", "Matching preprints to journal versions", ["biorxiv"], fetch_links, settings)

        def link():
            with db.connect() as conn:
                changes = conn.total_changes
                link_versions(conn, pairs)
                if conn.total_changes > changes or db.get_meta(conn, "ranked")[:10] != str(date.today()):       # periods count from the ranking
                    db.mark_stale(conn)

        def rank_early():
            link()
            ranking.rank_if_stale(progress)

        if chunks:
            stopped = threading.Event()

            def go_on(message):
                if stopped.is_set():
                    raise Stop

            def look_for_references():
                try:
                    collect_references(settings, go_on)
                except Stop:
                    pass

            # Meanwhile prepare what is here, so that only the new papers are left to do, and look for its reference lists.
            with meanwhile(prepare_ranking), meanwhile(look_for_references):
                try:
                    collect(chunks, settings, progress, rank_early)
                except BaseException:
                    stopped.set()
                    raise
        link()
        complete_rated(settings, progress)
        if references_due(settings):
            with meanwhile(prepare_ranking):
                collect_references(settings, progress)
        ranking.rank_if_stale(progress)
        with db.connect() as conn:
            if chunks:
                db.set_meta(conn, "last_update", datetime.now().isoformat(timespec="seconds"))
            added = conn.execute("SELECT count(*) FROM papers WHERE id > ? AND status='feed'", (newest,)).fetchone()[0]
            asked = conn.execute("SELECT max(at) FROM asked").fetchone()[0]
        progress("Up to date" if chunks or not asked else f"Up to date: checked {ago(asked)}")
        return added
    finally:
        update_lock.release()


# ---------- filling in ----------

REFERENCES_AGAIN_DAYS = 5       # reference lists often appear days after a paper does, so ask again
REFERENCES_GIVE_UP_DAYS = 60


def mark_checked(conn, paper_id, what):
    conn.execute("INSERT OR REPLACE INTO checked VALUES (?,?,?)", (paper_id, what, date.today().isoformat()))


def references_due(settings):
    """The papers to look up reference lists for: (id, DOI, whether it is rated)"""
    today = date.today()
    with db.connect() as conn:
        return conn.execute(
            """SELECT p.id, p.doi, p.id IN (SELECT paper_id FROM ratings) AS rated FROM papers p
               LEFT JOIN checked c ON c.paper_id = p.id AND c.what = 'refs'
               WHERE p.doi IS NOT NULL AND (p.status = 'feed' AND p.feed_date >= ? OR p.id IN (SELECT paper_id FROM ratings))
               AND p.id NOT IN (SELECT paper_id FROM citations)
               AND (c.at IS NULL OR c.at <= ? AND p.feed_date >= ?) ORDER BY rated DESC, p.feed_date DESC""",
            (str(today - timedelta(days=ranking.pool_days(settings))), str(today - timedelta(days=REFERENCES_AGAIN_DAYS)),
             str(today - timedelta(days=REFERENCES_GIVE_UP_DAYS)))).fetchall()


def collect_references(settings, progress=lambda message: None, only=None):
    """Fetch reference lists for papers without one. only: a list of paper ids, asked about one by one."""
    today, rows = date.today(), references_due(settings) if only is None else []
    if only is not None:
        with db.connect() as conn:
            rows = [row for row in conn.execute("SELECT id, doi, 1 AS rated FROM papers WHERE doi IS NOT NULL AND id NOT IN "
                                                "(SELECT paper_id FROM citations)") if row["id"] in only]
    found, error = 0, ""

    def look(batch):
        lists = openalex.references([row["doi"] for row in batch], settings)
        # Rated papers matter most, so look again for any the batch missed.
        without = [row["doi"] for row in batch if row["rated"] and row["doi"] not in lists]
        return {**lists, **{doi: refs or set() for doi, refs in zip(without, together(lambda doi: openalex.lookup(doi, settings), without))}}

    batches = [rows[i:i + openalex.BATCH] for i in range(0, len(rows), openalex.BATCH)]
    pool = ThreadPoolExecutor(4)
    try:
        for done, (batch, result) in enumerate(zip(batches, [pool.submit(look, batch) for batch in batches])):
            progress(f"Reference lists: {done * openalex.BATCH} of {len(rows)}")
            lists, before = result.result(), found
            with db.connect() as conn:
                for row in batch:
                    refs = lists.get(row["doi"], set())
                    if len(refs) > 1:       # one entry is only the paper itself
                        conn.execute("INSERT OR REPLACE INTO citations VALUES (?,?)", (row["id"], db.pack_works(int(ref[1:]) for ref in refs)))      # W123
                        found += 1
                    mark_checked(conn, row["id"], "refs")
                if only is None and found > before:     # otherwise the caller decides
                    db.mark_stale(conn)
    except Stop:
        raise
    except Exception as problem:            # citations are a bonus; trouble here must not stop an update
        error = f"{type(problem).__name__}: {problem}"[:500]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if rows and only is None:
        with db.connect() as conn:
            conn.execute("""INSERT INTO fetches (at, source, start, end, found, added, without_abstract, error)
                            VALUES (?, 'openalex', ?, ?, ?, ?, 0, ?)""",
                         (datetime.now().isoformat(timespec="seconds"), str(today), str(today), len(rows), found, error))


def prepare_ratings(settings):
    """Before re-ranking: fill in rated papers added since the last update. Quick, and does nothing when none are new."""
    complete_rated(settings)
    with db.connect() as conn:
        new = {row["paper_id"] for row in conn.execute("""SELECT DISTINCT paper_id FROM ratings WHERE rating = 1
            AND paper_id NOT IN (SELECT paper_id FROM checked WHERE what = 'refs')""")}
    if new:
        collect_references(settings, only=new)


def complete_rated(settings, progress=lambda message: None):
    """Imported papers sometimes have no abstract, which leaves the ranking little to learn from. Look once."""
    from paperfeed.seek import look_up
    with db.connect() as conn:
        rows = conn.execute("""SELECT id, doi, pmid FROM papers WHERE abstract = x'00' AND (doi IS NOT NULL OR pmid IS NOT NULL)
                               AND id IN (SELECT paper_id FROM ratings)
                               AND id NOT IN (SELECT paper_id FROM checked WHERE what = 'abstract')""").fetchall()
    for row in rows:
        progress("Finding missing abstracts for your picks")
        try:
            paper = look_up(row["doi"], row["pmid"], settings)
        except Exception:
            return                      # try again next time
        with db.connect() as conn:
            if paper and paper["abstract"]:
                store(conn, {**paper, "source": "import"})
                db.mark_stale(conn)
            mark_checked(conn, row["id"], "abstract")


# ---------- health ----------

SOURCE_NAMES = {"pubmed": "PubMed", "query": "PubMed searches", "biorxiv": "bioRxiv", "crossref": "Crossref",
                "links": "Preprint matching", "openalex": "Reference lists", "authors": "Authors"}
LOADS = {"pubmed": "papers from PubMed", "query": "papers from your PubMed searches", "biorxiv": "papers from bioRxiv", "crossref": "papers from Crossref",
         "links": "the links between preprints and journal versions", "openalex": "reference lists", "authors": "papers from the authors you follow"}


def health(conn):
    """One entry per source, with a warning when it failed in the last update or its results look wrong.

    "failure" is the id of its last failed fetch then, or None: a new failure is a new problem, also after you closed the
    message about the one before. What failed earlier and worked since is no problem any more."""
    report, since = [], db.get_meta(conn, "update_from")
    for source, name in SOURCE_NAMES.items():
        rows = conn.execute("SELECT * FROM fetches WHERE source=? ORDER BY id DESC LIMIT 200", (source,)).fetchall()
        if not rows:
            continue
        good = [row for row in rows if not row["error"]]
        warning = ""
        failed = [row for row in rows if row["error"] and row["id"] > (int(since) if since else rows[0]["id"] - 1)]
        if failed:
            warning = failed[0]["error"]
        elif source not in ("links", "query", "openalex", "authors"):
            recent = [row for row in good if row["at"] >= (datetime.now() - timedelta(days=14)).isoformat()]
            days = sum((date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days + 1 for r in recent)
            found = sum(row["found"] for row in recent)
            older = [row for row in good if row not in recent]
            older_days = sum((date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days + 1 for r in older)
            older_rate = sum(row["found"] for row in older) / older_days if older_days else 0
            if days >= 5 and found == 0:
                warning = "No papers returned for several days. The service or its format may have changed."
            elif days >= 5 and older_days >= 14 and found / days < older_rate * 0.25:
                warning = "Returning far fewer papers than it used to."
            elif source != "crossref" and found >= 20 and sum(r["without_abstract"] for r in recent) > found * 0.6:
                warning = "Most papers arrived without an abstract. The format may have changed."
        report.append({"name": name, "source": source, "warning": warning, "failure": failed[0]["id"] if failed else None,
                       "last_success": good[0]["at"] if good else "",
                       "found": sum(row["found"] for row in good), "added": sum(row["added"] for row in good),
                       "recent": rows[:8]})
    return report
