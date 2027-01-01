"""The browser interface. Runs on this computer only."""
import hashlib
import json
import math
import re
import threading
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

from flask import Flask, abort, flash, jsonify, redirect, render_template, request, url_for
from markupsafe import Markup

from paperfeed import backup, db, embed, ingest, paper_map, ranking, seek, settings as settings_file, versions
from paperfeed.sources import crossref, openalex, zotero
from paperfeed.sources.http import SourceError, online
from paperfeed.text import clean_date, clean_doi, find_pmid

app = Flask(__name__)
app.secret_key = "local-only"       # used for one-off page messages, not for any login
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

PERIODS = [7, 14, 30, 90]    # days; longer ones appear once the look-back setting covers them, see periods
LONGER_PERIODS = [180, 365]
REFETCH_DAYS = 30           # "Refetch recent" goes back this far at most
MOST_DAYS = 365             # about where re-ranking stops feeling quick
UPDATE_AFTER_HOURS = 12
LOOK_EVERY = 1800           # seconds between checks whether an update or a backup is due
PAGE = 40
SCORES_SENT = 1000          # so that papers still on the screen can show a new score, even if they fell far
job_lock = threading.Lock()
job = {"running": False, "message": "", "failed": False, "restart": False, "refetch": False, "added": None}


class Restart(ingest.Stop):
    """Raised inside an update to abandon it and begin again."""


# ---------- background work ----------

def start_update():
    """Start now. If an update is running, it restarts with the current settings; finished chunks are kept."""
    with job_lock:
        if job["running"]:
            job.update(restart=True, message="Restarting")
            return
        job.update(running=True, message="Starting", failed=False, restart=False, added=None)

    def report(message):
        if job["restart"]:
            raise Restart
        job["message"] = message

    def work():
        while True:
            try:
                if job["refetch"]:
                    job["refetch"] = False
                    start = date.today() - timedelta(days=min(settings_file.load()["look_back_days"], REFETCH_DAYS))
                    with db.connect() as conn:
                        conn.execute("UPDATE coverage SET end=min(end, ?)", (str(start),))
                job["added"] = ingest.run_update(progress=report)
            except Restart:
                pass
            except Exception as error:
                app.logger.exception("Update failed")
                job.update(message=f"Update failed: {error}", failed=True)
            with job_lock:
                if not job["restart"]:
                    job["running"] = False
                    return
                job.update(restart=False, failed=False)

    threading.Thread(target=work, daemon=True).start()


def update_if_due():
    settings = settings_file.load()
    with db.connect() as conn:
        last = db.get_meta(conn, "last_update")
        ranked = conn.execute("SELECT 1 FROM rankings").fetchone()      # not after an upgrade that changed the ranking
    due = not last or not ranked or datetime.fromisoformat(last) < datetime.now() - timedelta(hours=UPDATE_AFTER_HOURS)
    if due and settings["tabs"] and (settings["journals"] or settings["categories"] or settings_file.followed_authors(settings)):
        start_update()


def keep_up():
    """Runs for as long as the app does, which can be weeks: updates and backs up whenever that is due."""
    while True:
        wait = LOOK_EVERY
        try:
            if not job["running"]:          # starting an update again would restart it
                if online():
                    update_if_due()
                else:
                    wait = 60               # often just after login or sleep
        except Exception:
            app.logger.exception("Could not start an update")
        try:
            backup.if_due()
        except Exception:
            app.logger.exception("Backup failed")
        time.sleep(wait)


# ---------- shared ----------

@app.before_request
def local_requests_only():
    """Stops other websites open in the same browser from sending commands to this app."""
    if urlsplit(f"//{request.host}").hostname not in ("127.0.0.1", "localhost"):
        abort(403)
    origin = request.headers.get("Origin")
    if request.method == "POST" and origin and urlsplit(origin).netloc != request.host:
        abort(403)


@app.after_request
def never_from_cache(response):
    """Without this, the Back button shows the feed as it was before you rated papers."""
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    return response


def count_papers(conn):
    """Everything ever collected, whatever became of it, except what you imported."""
    return conn.execute("SELECT count(*) FROM papers WHERE status != 'imported'").fetchone()[0]


def in_words(parts):
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


def describe_problems(warnings):
    """The message at the top of every page: what went wrong, and a key that changes when something else does."""
    failed = [entry for entry in warnings if entry.get("failure")]
    odd = [entry for entry in warnings if entry.get("source") and not entry["failure"]]
    text = []
    if failed:
        lost = [ingest.LOADS[entry["source"]] for entry in failed]
        papers = [each.removeprefix("papers from ") for each in lost if each.startswith("papers from ")]
        others = [each for each in lost if not each.startswith("papers from ")]
        text += [f"Failed to load papers from {in_words(papers)}."] if papers else []
        text += [f"Failed to load {in_words(others)}."] if others else []
        text.append("The next update tries again.")
    if odd:
        text.append(f"{in_words([entry['name'] for entry in odd])} returned unusual results.")
    if any(entry["name"] == "Text model" for entry in warnings):
        text.append("The text model did not load, so papers are ranked by word matching.")
    return {"text": " ".join(text), "key": " ".join(str(entry.get("failure") or f"{entry['name']}: {entry['warning']}") for entry in warnings)}


@app.context_processor
def shared_values():
    with db.connect() as conn:
        warnings = [entry for entry in ingest.health(conn) if entry["warning"]]
        method = db.get_meta(conn, "method")
        if method.startswith(embed.TFIDF) and settings_file.load()["model"] != embed.TFIDF:
            reason = method.removeprefix(embed.TFIDF).strip(" ()")
            warnings.append({"name": "Text model", "warning": f"Ranking by word matching instead. {reason}."})
        last_update = db.get_meta(conn, "last_update")
        stale = db.get_meta(conn, "stale", "1") == "1" and bool(settings_file.load()["tabs"])
        to_assign = conn.execute("SELECT count(*) FROM import_queue").fetchone()[0]
        scanned_in_all = count_papers(conn)
        problem = describe_problems(warnings)
        if db.get_meta(conn, "closed_problem") == problem["key"]:
            problem = None
    return {"problem": problem if warnings else None, "tabs": settings_file.load()["tabs"], "job": job, "warnings": warnings, "last_update": last_update,
            "method": method, "to_assign": to_assign, "scanned_in_all": scanned_in_all, "stale": stale,
            "cutoff": settings_file.load()["cutoff"], "word_matching": method.startswith(embed.TFIDF), "weights": ranking.WEIGHTS}


@app.template_filter("day")
def show_day(value):
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return value or ""
    return f"{moment.day} {moment:%b}" + ("" if moment.year == date.today().year else f" {moment.year}")


@app.template_filter("month")
def show_month(published):
    """A publication date as "Dec 2026", or just the year when that is all there is."""
    published = clean_date(published)
    return f"{date.fromisoformat(published[:7] + '-01'):%b %Y}" if len(published) >= 7 else published


@app.template_filter("names")
def show_names(authors):
    authors = json.loads(authors) if isinstance(authors, str) else authors
    return ", ".join(authors) if len(authors) <= 2 else f"{authors[0]}, …, {authors[-1]}"


@app.template_filter("marked")
def mark_words(text, reference):
    """The text with the words searched for marked."""
    words = tuple(seek.words_of(reference))
    marked = lambda part: words and "".join(seek.words_of(part)).startswith(words)
    return Markup("").join(Markup("<mark>{}</mark>").format(part) if marked(part) else part for part in re.split(r"([^\W_]+)", text))


@app.template_filter("found_names")
def show_found_names(authors, reference):
    """Like names, with the authors searched for in between."""
    authors, words = json.loads(authors), tuple(seek.words_of(reference))
    wanted = [any(len(word) > 1 and word.startswith(tuple(each for each in words if len(each) > 1)) for word in seek.words_of(name)) for name in authors]
    shown = [at for at in range(len(authors)) if at in (0, len(authors) - 1) or wanted[at]]
    parts = [("" if not n else ", " if at == shown[n - 1] + 1 else ", …, ") + authors[at] for n, at in enumerate(shown)]
    return mark_words("".join(parts), reference)


@app.template_filter("all_names")
def show_all_names(authors):
    return ", ".join(json.loads(authors or "[]"))


@app.template_filter("out_of_100")
def show_score(score):
    return ranking.display_score(score)


app.template_filter("log")(math.log)


@app.template_filter("link")
def show_link(paper):
    if paper["doi"]:
        return f"https://doi.org/{paper['doi']}"
    return f"https://pubmed.ncbi.nlm.nih.gov/{paper['pmid']}/" if paper["pmid"] else ""


def set_rating(conn, paper_id, tab_id, rating, origin, added=None):
    for other in versions.records_of(conn, paper_id):       # a rating is of the paper, whichever record it was given to
        if rating == 0 or other != paper_id:
            conn.execute("DELETE FROM ratings WHERE paper_id=? AND tab_id=?", (other, tab_id))
    if rating != 0:
        # A rating keeps its date when it changes, so editing does not make it count as new.
        added = added or conn.execute("SELECT min(added) FROM ratings WHERE paper_id=?", (paper_id,)).fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO ratings VALUES (?,?,?,?,?)",
                     (paper_id, tab_id, rating, origin, added or date.today().isoformat()))
    db.mark_stale(conn, rated=ranking.knows(paper_id))


# ---------- feed ----------

def periods(settings):
    reach = settings["look_back_days"]
    return PERIODS + sorted({days for days in [*LONGER_PERIODS, reach] if PERIODS[-1] < days <= reach})


def asked_period(conn):
    """The feed's period: the one in the address, or else the one last used. Choosing one saves it."""
    saved = int(db.get_meta(conn, "period", PERIODS[0]))
    days, offered = request.args.get("days", type=int), periods(settings_file.load())
    if days not in offered:
        return saved if saved in offered else offered[-1] if saved > offered[-1] else offered[0]
    if days != saved:
        db.set_meta(conn, "period", days)
    return days


@app.get("/")
def home():
    tabs = settings_file.load()["tabs"]
    return redirect(url_for("feed", tab_id=tabs[0]["id"]) if tabs else url_for("show_settings", _anchor="topics"))


@app.get("/tab/<tab_id>")
def feed(tab_id):
    settings = settings_file.load()
    if tab_id not in [tab["id"] for tab in settings["tabs"]]:
        return redirect(url_for("home"))        # an old link to a removed tab
    if not ranking.ready and not app.testing:
        threading.Thread(target=ranking.warm, daemon=True).start()
    ranking.refresh([tab_id], wait=not job["running"])
    with db.connect() as conn:
        days = asked_period(conn)
    # The page asks for the other tabs ahead of time, and again when you open one. Mostly nothing has changed by then.
    tag = hashlib.sha1(repr([ranking.version(), request.full_path, days, str(date.today()), job]).encode()).hexdigest()
    if request.if_none_match.contains(tag):
        return "", 304
    with db.connect() as conn:
        papers = ranking.feed_papers(conn, settings, days)
        view = ranking.tab_view(papers, settings, tab_id)
        side = "rejects" if request.args.get("side") == "rejects" else "picks"
        tab, by_topic = next(tab for tab in settings["tabs"] if tab["id"] == tab_id), settings_file.topic_tabs(settings)
        rated = {name: ranking.list_rated(conn, tab_id, rating) if tab in by_topic else [] for name, rating in (("picks", 1), ("rejects", -1))}
        more = min(max(request.args.get("more", PAGE, type=int), 0), 2000)      # papers below the cutoff to include
        listed = ranking.with_details(conn, view["papers"][:view["shown"]])
        below = ranking.with_details(conn, view["papers"][view["above"]:view["above"] + more])
        view["wildcards"] = ranking.with_details(conn, view["wildcards"])
        view["skipped"] = ranking.with_details(conn, view["skipped"])
        counts = {row["tab_id"]: row["n"] for row in conn.execute(
            "SELECT tab_id, count(*) AS n FROM ratings WHERE rating=1 GROUP BY tab_id")}
        stats = ranking.spread(conn, settings, view["papers"] if tab in by_topic else [], tab_id)
        covered = {key for key, in conn.execute("SELECT key FROM coverage WHERE source='authors'")}
        to_collect = [author["name"] for author in tab["authors"] or [] if author["id"] not in covered]
        last = conn.execute("SELECT error FROM fetches WHERE source='authors' ORDER BY id DESC LIMIT 1").fetchone()
        scanned = ranking.count_scanned(papers, tab_id)
        ranked = conn.execute("SELECT 1 FROM rankings WHERE tab_id=?", (tab_id,)).fetchone()
        fetched = conn.execute("SELECT count(*) FROM papers WHERE status='feed'").fetchone()[0]
    scores = {paper["id"]: ranking.display_score(paper["scores"][tab_id]) for paper in view["papers"][:SCORES_SENT]} if tab in by_topic else {}
    page = render_template("feed.html", view=view, scores=scores, tab_id=tab_id, days=days, side=side, rated=rated, scanned=scanned, to_collect=to_collect, authors_failed=bool(last and last["error"]), periods=periods(settings),
                           listed=listed, below=below, more=more, page=PAGE, stats=stats, counts=counts, fetched=fetched, ranked=ranked,
                           to_rate=ranking.count_to_rate(papers, settings),
                           by_id={tab["id"]: tab for tab in settings["tabs"]})
    return page, {"ETag": f'"{tag}"'}


@app.get("/paper/<int:paper_id>")
def paper_in_tabs(paper_id):
    """What an opened abstract shows below it on every page: the paper's score in each tab, with the buttons to rate it there."""
    with db.connect() as conn:
        if not conn.execute("SELECT 1 FROM papers WHERE id=?", (paper_id,)).fetchone():
            abort(404)
        places = ranking.in_each_tab(conn, settings_file.load(), paper_id)
    return render_template("in_tabs.html", places=places)


@app.get("/counts")
def counts():
    """The badge numbers, after an update changed them."""
    settings = settings_file.load()
    with db.connect() as conn:
        return jsonify(ranking.count_to_rate(ranking.feed_papers(conn, settings, asked_period(conn)), settings))


@app.get("/saved")
def saved():
    with db.connect() as conn:
        shown, ratings = versions.shown_instead(conn), ranking.all_ratings(conn)
        chosen = {shown.get(paper_id, paper_id) for paper_id, in conn.execute("SELECT id FROM papers WHERE saved=1")}
        in_zotero = {shown.get(paper_id, paper_id) for paper_id, in conn.execute("SELECT paper_id FROM in_zotero")}
        papers = [{**dict(row), "in_zotero": row["id"] in in_zotero, "ratings": ratings.get(row["id"], {})} for row in conn.execute(
            "SELECT * FROM papers WHERE id IN (SELECT value FROM json_each(?)) ORDER BY feed_date DESC", (json.dumps(list(chosen)),))]
    # A paper is listed under every tab you picked it in
    groups = [(tab, [paper for paper in papers if paper["ratings"].get(tab["id"]) == 1]) for tab in settings_file.topic_tabs(settings_file.load())]
    placed = {paper["id"] for _, members in groups for paper in members}
    groups.append((None, [paper for paper in papers if paper["id"] not in placed]))
    return render_template("saved.html", groups=[(tab, members) for tab, members in groups if members])


@app.post("/rate")
def rate():
    """rating 1 (pick), -1 (reject), or 0 to clear. tab '*' means every tab. In a tab that follows authors you can only skip."""
    data = request.get_json()
    settings = settings_file.load()
    known = [tab["id"] for tab in (settings_file.topic_tabs(settings) if data["rating"] else settings["tabs"])]       # clearing takes back a skip
    chosen = known if data["tab"] == "*" else [data["tab"]]
    if data["rating"] not in (1, 0, -1) or not set(chosen) <= set(known):
        abort(400)
    with db.connect() as conn:
        for tab_id in chosen:
            if data["tab"] != "*":
                unskip(conn, data["paper"], tab_id)
            if data["rating"] or has_rating(conn, data["paper"], tab_id):
                set_rating(conn, data["paper"], tab_id, data["rating"], "feed")
    return jsonify(ok=True)


def has_rating(conn, paper_id, tab_id):
    return any(conn.execute("SELECT 1 FROM ratings WHERE paper_id=? AND tab_id=?", (record, tab_id)).fetchone()
               for record in versions.records_of(conn, paper_id))


def unskip(conn, paper_id, tab_id):
    conn.executemany("DELETE FROM skipped WHERE paper_id=? AND tab_id=?", [(record, tab_id) for record in versions.records_of(conn, paper_id)])


@app.post("/save")
def save_paper():
    data = request.get_json()
    with db.connect() as conn:
        records = [data["paper"]] if data["saved"] else versions.records_of(conn, data["paper"])
        conn.executemany("UPDATE papers SET saved=? WHERE id=?", [(int(bool(data["saved"])), paper_id) for paper_id in records])
    return jsonify(ok=True)


@app.post("/skip")
def skip_paper():
    """Hide a paper from one tab without teaching the ranking anything. A rating it had there is cleared."""
    data = request.get_json()
    if data["tab"] not in [tab["id"] for tab in settings_file.load()["tabs"]]:
        abort(400)
    with db.connect() as conn:
        if not data["skipped"]:
            unskip(conn, data["paper"], data["tab"])
        else:
            if has_rating(conn, data["paper"], data["tab"]):
                set_rating(conn, data["paper"], data["tab"], 0, "")
            conn.execute("INSERT OR IGNORE INTO skipped VALUES (?,?)", (data["paper"], data["tab"]))
    return jsonify(ok=True)


@app.post("/cutoff")
def set_cutoff():
    """A tab's own cutoff: a score, "auto" for the one that separates its picks and rejects best, or null to follow the general one."""
    data, settings = request.get_json(), settings_file.load()
    tab = next((tab for tab in settings["tabs"] if tab["id"] == data["tab"]), None) or abort(400)
    value = data["cutoff"]
    if value == "auto":
        with db.connect() as conn:
            value = ranking.spread(conn, settings, [], tab["id"])["best"] or abort(400)
    tab["cutoff"] = None if value is None else min(max(int(value), 1), 99)
    settings_file.save(settings)
    return jsonify(cutoff=settings_file.cutoff(settings, tab["id"]))


@app.post("/tabs/order")
def order_tabs():
    settings, order = settings_file.load(), request.get_json()["tabs"]
    settings["tabs"].sort(key=lambda tab: order.index(tab["id"]) if tab["id"] in order else len(order))
    settings_file.save(settings)
    return jsonify(ok=True)


@app.post("/rerank")
def rerank():
    """Score the papers already here with the current settings and ratings. Fetches no new papers."""
    ingest.prepare_ratings(settings_file.load())
    with db.connect() as conn:
        db.mark_stale(conn)
    ranking.rank_if_stale()
    return jsonify(ok=True)


@app.post("/update")
def update():
    """{"refetch": true} also collects the look-back period again, not just what is new."""
    if (request.get_json(silent=True) or {}).get("refetch"):
        job["refetch"] = True
    start_update()
    return jsonify(job)


@app.get("/problem")
def show_problem():
    return render_template("problem.html")


@app.post("/problem/close")
def close_problem():
    """Hide this message until something else goes wrong. Settings > Sources still shows the problem."""
    with db.connect() as conn:
        db.set_meta(conn, "closed_problem", str(request.get_json()["key"]))
    return jsonify(ok=True)


@app.get("/favicon.ico")
def icon():
    """Safari asks for this address whatever the page says."""
    return app.send_static_file("icon-32.png")


@app.get("/status")
def status():
    with db.connect() as conn:
        return jsonify(**job, ranked=db.get_meta(conn, "ranked"), stale=db.get_meta(conn, "stale", "1") == "1", scanned=count_papers(conn))


# ---------- ratings ----------

@app.get("/ratings")
def show_ratings():
    with db.connect() as conn:
        queue = [dict(row) for row in conn.execute(
            """SELECT p.*, q.collection, q.added AS queue_added FROM import_queue q JOIN papers p ON p.id=q.paper_id
               ORDER BY q.added DESC, p.id LIMIT 50""")]
        collections = conn.execute(
            "SELECT collection, count(*) AS n FROM import_queue GROUP BY collection ORDER BY collection").fetchall()
        known = {tab["id"] for tab in settings_file.topic_tabs(settings_file.load())}
        current = {}        # paper id -> paper with its rating in each tab, and when it got that (a number that only grows)
        for row in conn.execute("SELECT p.*, r.tab_id, r.rating, r.rowid AS turn FROM ratings r JOIN papers p ON p.id=r.paper_id"):
            if row["tab_id"] in known:
                paper = current.setdefault(row["id"], {**dict(row), "ratings": {}, "turns": {}})
                paper["ratings"][row["tab_id"]], paper["turns"][row["tab_id"]] = row["rating"], row["turn"]
        for paper in queue:
            paper["ratings"] = current.get(paper["id"], {}).get("ratings", {})
        reports = json.loads(db.get_meta(conn, "import_report", "[]"))
        announce = db.get_meta(conn, "import_news") == "1"      # once; afterwards it stays under Add papers
        if announce:
            db.set_meta(conn, "import_news", "0")
    # Latest pick first. A paper with only rejects goes by when those were made.
    latest = lambda paper: max([turn for tab_id, turn in paper["turns"].items() if paper["ratings"][tab_id] == 1] or paper["turns"].values())
    current = sorted(current.values(), key=latest, reverse=True)
    tally = {tab_id: sum(paper["ratings"].get(tab_id) == 1 for paper in current) for tab_id in known}
    return render_template("ratings.html", queue=queue, collections=collections, current=current, tally=tally, announce=announce,
                           report={"ready": sum(entry["ready"] for entry in reports),
                                   "known": sum(entry["known"] for entry in reports),
                                   "known_ids": [i for entry in reports for i in entry.get("known_ids", [])],
                                   "failed": [entry for one in reports for entry in one["failed"]]} if reports else None)


def queue_papers(papers, collection, failed=(), again=False):
    """papers: pairs of (record, or id of a stored paper, date added); failed: pairs of (title, reason). Returns this import's report.

    Papers already rated are only counted, unless again is set: then they are queued to be assigned again.
    """
    report = {"collection": collection, "ready": 0, "known": 0, "known_ids": [],
              "failed": [list(entry) for entry in failed]}
    seen = set()        # the same paper can be listed twice, for example by DOI and by PubMed ID
    for paper, added in papers:
        try:
            with db.connect() as conn:
                paper_id = paper if isinstance(paper, int) else ingest.store(conn, paper)[0]
                if paper_id in seen:
                    continue
                seen.add(paper_id)
                rated = conn.execute("SELECT 1 FROM ratings WHERE paper_id=?", (paper_id,)).fetchone()
                queued = conn.execute("SELECT 1 FROM import_queue WHERE paper_id=?", (paper_id,)).fetchone()
                if again or not (rated or queued):
                    conn.execute("INSERT OR REPLACE INTO import_queue VALUES (?,?,?)", (paper_id, collection, added or ""))
                    report["ready"] += 1
                else:
                    report["known"] += 1
                    if rated and not queued:
                        report["known_ids"].append(paper_id)
        except Exception as error:
            title = f"Paper {paper}" if isinstance(paper, int) else paper["title"]
            app.logger.exception("Import failed for %s", title)
            report["failed"].append([title, f"could not be saved ({type(error).__name__})"])
    return report


def finish_import(reports):
    """Announce the outcome on the Ratings page. It is kept under Add papers until the next import."""
    with db.connect() as conn:
        db.set_meta(conn, "import_news", "1")
        db.set_meta(conn, "import_report", json.dumps(reports))
    return redirect(url_for("show_ratings"))


@app.post("/ratings/report/again")
def assign_known():
    """Queue the last import's already-rated papers too, so they can be put in other tabs."""
    today = date.today().isoformat()
    with db.connect() as conn:
        reports = json.loads(db.get_meta(conn, "import_report", "[]"))
        for entry in reports:
            for paper_id in entry.get("known_ids", []):
                conn.execute("INSERT OR IGNORE INTO import_queue VALUES (?,?,?)", (paper_id, entry["collection"], today))
                entry["ready"] += 1
                entry["known"] -= 1
            entry["known_ids"] = []
    return finish_import(reports)


@app.get("/zotero/collections")
def zotero_collections():
    try:
        return jsonify(collections=zotero.collections())
    except SourceError as error:
        return jsonify(error=str(error))


@app.post("/zotero/add")
def add_to_zotero():
    data = request.get_json()
    with db.connect() as conn:
        paper = conn.execute("SELECT * FROM papers WHERE id=?", (data["paper"],)).fetchone()
        key = db.get_meta(conn, "zotero_key")
    if not paper:
        abort(404)
    try:
        already, key = zotero.add(dict(paper), data["collection"], key)     # may wait for you to answer Zotero
    except SourceError as error:
        return jsonify(error=str(error))
    with db.connect() as conn:
        db.set_meta(conn, "zotero_key", key)
        conn.execute("INSERT OR IGNORE INTO in_zotero VALUES (?)", (data["paper"],))
    return jsonify(already=already)


@app.post("/zotero/find")
def find_in_zotero():
    """Which saved papers are in your library already, added by hand or before the app kept track. Silent if Zotero is closed."""
    with db.connect() as conn:
        papers = conn.execute("SELECT * FROM papers WHERE saved=1 AND id NOT IN (SELECT paper_id FROM in_zotero)").fetchall()
    found = []
    try:
        for paper in papers:
            if zotero.find_item(paper):
                found.append(paper["id"])
    except SourceError:
        pass
    if found:
        with db.connect() as conn:
            conn.executemany("INSERT OR IGNORE INTO in_zotero VALUES (?)", [(paper_id,) for paper_id in found])
    return jsonify(found=found)


@app.post("/ratings/zotero")
def import_zotero():
    reports = []
    for choice in request.form.getlist("collection"):
        key, _, name = choice.partition("|")
        try:
            papers, failed = zotero.items(key)
        except SourceError as error:
            papers, failed = [], [(f"The whole collection \"{name}\"", str(error))]
        reports.append(queue_papers(papers, name, failed))
    return finish_import(reports)


@app.post("/ratings/file")
def import_file():
    upload = request.files.get("file")
    if not upload or not upload.filename:
        return redirect(url_for("show_ratings"))
    try:
        papers, failed = zotero.read_export(upload.read())
    except SourceError as error:
        papers, failed = [], [(upload.filename, str(error))]
    return finish_import([queue_papers(papers, upload.filename, failed)])


@app.post("/ratings/dois")
def import_dois():
    settings, found, failed = settings_file.load(), [], []
    for line in dict.fromkeys(line.strip() for line in request.form["dois"].splitlines() if line.strip()):
        doi = clean_doi(line)
        pmid = None if doi else find_pmid(line)
        if not doi and not pmid:
            failed.append((line, "no DOI or PubMed ID in it"))
            continue
        with db.connect() as conn:
            stored = seek.find_stored(conn, doi, pmid)
        if stored and stored["abstract"]:       # already here, so there is nothing to look up
            found.append((stored["id"], date.today().isoformat()))
            continue
        try:
            paper = seek.look_up(doi, pmid, settings)
        except SourceError as error:
            failed.append((line, f"could not be looked up. {error}"))
            continue
        if paper:
            found.append(({**paper, "source": "import"}, date.today().isoformat()))
        else:
            failed.append((line, "not found in PubMed, Crossref or bioRxiv"))
    return finish_import([queue_papers(found, "Pasted papers", failed, again=True)])      # asked for by name


@app.post("/ratings/assign")
def assign_paper():
    """One paper and the tabs it belongs in. Tabs it was in before and that are not listed are cleared.

    Returns the ratings as they were; {"undo": {collection, added, ratings}} puts everything back.
    """
    data = request.get_json()
    paper_id, known = data["paper"], {tab["id"] for tab in settings_file.topic_tabs(settings_file.load())}
    with db.connect() as conn:
        if "undo" in data:
            undo = data["undo"]
            conn.execute("DELETE FROM ratings WHERE paper_id=?", (paper_id,))
            for tab_id, rating, origin, added in undo["ratings"]:
                conn.execute("INSERT INTO ratings VALUES (?,?,?,?,?)", (paper_id, tab_id, 1 if rating > 0 else -1, origin, added))
            conn.execute("INSERT OR IGNORE INTO import_queue VALUES (?,?,?)", (paper_id, undo["collection"], undo["added"]))
            db.mark_stale(conn)
            return jsonify(ok=True)
        before = [tuple(row) for row in conn.execute(
            "SELECT tab_id, rating, origin, added FROM ratings WHERE paper_id=?", (paper_id,))]
        ratings, chosen = {row[0]: row[1] for row in before}, set(data["tabs"]) & known
        queued = conn.execute("SELECT added FROM import_queue WHERE paper_id=?", (paper_id,)).fetchone()
        in_already = {tab_id for tab_id in known if ratings.get(tab_id) == 1}
        for tab_id in chosen - in_already:      # before clearing, because a rating passes its date on (set_rating)
            set_rating(conn, paper_id, tab_id, 1, "import", queued["added"] if queued and not before else None)
        for tab_id in in_already - chosen:
            set_rating(conn, paper_id, tab_id, 0, "")
        conn.execute("DELETE FROM import_queue WHERE paper_id=?", (paper_id,))
    return jsonify(ratings=before)


def assigned_message(new, already, name):
    if not already:
        return f"{new} added to {name}."
    if not new:
        return f"Already in {name}, nothing new." if already == 1 else f"All {already} were already in {name}."
    return f"{new} new in {name}. {already} {'was' if already == 1 else 'were'} already there."


@app.post("/ratings/assign-all")
def assign_collection():
    collection, tab_id = request.form["collection"], request.form["tab"]
    names = {tab["id"]: tab["name"] for tab in settings_file.load()["tabs"]}
    if tab_id and tab_id not in names:
        abort(400)
    already = 0
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM import_queue WHERE collection=?", (collection,)).fetchall()
        for row in rows:
            if not tab_id:
                continue
            ratings = {each["tab_id"]: each["rating"] for each in conn.execute(
                "SELECT tab_id, rating FROM ratings WHERE paper_id=?", (row["paper_id"],))}
            if ratings.get(tab_id) == 1:
                already += 1
            else:
                set_rating(conn, row["paper_id"], tab_id, 1, "import", None if ratings else row["added"])
        conn.execute("DELETE FROM import_queue WHERE collection=?", (collection,))
    flash(assigned_message(len(rows) - already, already, names[tab_id]) if tab_id else f"{len(rows)} discarded.")
    return redirect(url_for("show_ratings"))


# ---------- seek a paper ----------

@app.route("/seek", methods=["GET", "POST"])
def show_seek():
    if request.method == "GET":
        threading.Thread(target=seek.get_ready, daemon=True).start()       # so that the first suggestions come quickly
    result = paper = None
    reference = request.form.get("reference", "").strip()
    chosen = request.form.get("paper", type=int)
    if reference or chosen:
        result = seek.diagnose(reference, settings_file.load(), paper_id=chosen)
        if "paper_id" in result:
            with db.connect() as conn:
                paper = dict(conn.execute("SELECT * FROM papers WHERE id=?", (result["paper_id"],)).fetchone())
    return render_template("seek.html", reference=reference, result=result, paper=paper)


@app.get("/seek/suggest")
def suggest_papers():
    reference = request.args.get("q", "").strip()
    with db.connect() as conn:
        found, total = seek.suggest(conn, reference)
    return render_template("found.html", found=found, total=total, reference=reference)


@app.post("/seek/apply")
def apply_seek():
    settings = settings_file.load()
    done = []
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM papers WHERE id=?", (request.form["paper"],)).fetchone()
        fixes = request.form.getlist("fix")
        if "unskip" in fixes:
            conn.execute("DELETE FROM skipped WHERE paper_id=?", (row["id"],))
            done.append("Back in the feed.")
    fixes = [fix for fix in fixes if fix != "unskip"]
    if fixes:
        names = {tab["id"]: tab["name"] for tab in settings["tabs"]}
        for fix in fixes:
            seek.apply_fix(fix, row, settings)
            if fix == "journal":
                done.append(f"{row['journal']} added to sources.")
            elif fix == "category":
                done.append(f"bioRxiv {row['category']} added to sources.")
            else:
                tab_id, term = fix.split("|", 2)[1:]
                done.append(f"\"{term}\" is no longer excluded from {names.get(tab_id, 'that tab')}.")
        settings_file.save(settings)
        with db.connect() as conn:
            ingest.recheck(conn, settings)
    # A new source has nothing in it until the next update, so its message offers one.
    flash(" ".join(done) or "Nothing was selected.", "source" if {"journal", "category"} & set(fixes) else "message")
    return redirect(url_for("show_seek"))


# ---------- map ----------

@app.get("/map")
def show_map():
    return render_template("map.html")


drawn = {}                  # view -> (version of the database it is from, its data)
drawing = threading.Lock()


def draw(view, build):
    """The data of a view of the map, made again only if anything changed."""
    ranking.refresh([tab["id"] for tab in settings_file.load()["tabs"]], wait=not job["running"])
    with drawing:
        version = ranking.version(), date.today()
        if drawn.get(view, [None])[0] != version:
            drawn[view] = version, json.dumps(build(settings_file.load()), separators=(",", ":"))
    return app.response_class(drawn[view][1], mimetype="application/json")


@app.get("/map/data")
def map_data():
    return draw("tabs", paper_map.build)


@app.get("/map/space")
def map_space():
    return draw("space", paper_map.build_space)


# ---------- settings ----------

@app.get("/settings")
def show_settings():
    with db.connect() as conn:
        report = ingest.health(conn)
        dropped = conn.execute("""SELECT drop_reason, count(*) AS n FROM papers WHERE status='dropped'
                                  GROUP BY drop_reason ORDER BY n DESC LIMIT 15""").fetchall()
    return render_template("settings.html", settings=settings_file.load(), version=settings_version(settings_file.load()), all_categories=settings_file.BIORXIV_CATEGORIES,
                           starter_count=starter_count(), data_folder=db.data_dir(),
                           report=report, dropped=dropped, backed_up=backup.last_day())


def starter_count():
    """How many journals the starter button offers. 0 hides it: once an update has run, or every one is followed."""
    with db.connect() as conn:
        if db.get_meta(conn, "last_update"):
            return 0
    followed = {issn for journal in settings_file.load()["journals"] for issn in journal["issns"]}
    return sum(not followed & set(journal["issns"]) for journal in settings_file.STARTER_JOURNALS)


def split_lines(value):
    return list(dict.fromkeys(line.strip() for line in value.splitlines() if line.strip()))


def settings_version(settings):
    """Tells whether the Settings page shows what is stored. Journals are left out, as they are saved one by one."""
    return hashlib.sha1(json.dumps({**settings, "journals": None}, sort_keys=True).encode()).hexdigest()


def ranked_by(settings):
    """The settings that scores depend on. The others need no new ranking."""
    return settings["model"], settings["look_back_days"], {tab["id"]: [tab[name] for name in ("description", "required_terms", "excluded_terms")]
                                                           for tab in settings_file.topic_tabs(settings)}


@app.post("/settings")
def save_settings():
    """The page sends the whole form after every change. Returns what the page needs to know: whether a new ranking is due
    ("stale"), whether an update would bring papers the change asks for ("fetch"), and each tab's color."""
    settings, before = settings_file.load(), settings_file.load()
    current, tabs = {tab["id"]: tab for tab in settings["tabs"]}, []
    fields = [request.form.getlist(f"tab_{name}") for name in ("id", "name", "color", "description", "required", "excluded", "cutoff", "authors")]
    if len({len(values) for values in fields}) > 1 or request.form.get("version") not in (None, settings_version(before)):
        return jsonify(error="Not saved, because the settings were changed elsewhere since this page was opened"), 409
    for tab_id, name, color, description, required, excluded, cutoff, authors in zip(*fields):
        name = name.strip() or current.get(tab_id, {}).get("name")
        if not name:                            # a new tab, not named yet
            continue
        tab = settings_file.new_tab(name, description, split_lines(required), split_lines(excluded),
                                    min(max(int(cutoff), 1), 99) if cutoff.strip().isdigit() else None,
                                    [{"id": each["id"], "name": each["name"]} for each in json.loads(authors)] if authors else None)
        if re.fullmatch("[0-9a-f]{8}", tab_id):     # the page chooses it, so that undoing a removal brings back the tab with its ratings
            tab["id"] = tab_id
        if color.isdigit():
            tab["color"] = int(color) % settings_file.TAB_COLORS
        tabs.append(tab)
    for tab in tabs:
        tab.setdefault("color", settings_file.free_color(tabs))
    settings["tabs"] = tabs
    settings["categories"] = [c for c in request.form.getlist("category") if c in settings_file.BIORXIV_CATEGORIES]
    settings["pubmed_queries"] = split_lines(request.form.get("pubmed_queries", ""))
    for name, low, high in (("cutoff", 1, 99), ("wildcards", 0, 20), ("look_back_days", 1, MOST_DAYS)):
        settings[name] = min(max(request.form.get(name, settings[name], type=int), low), high)
    for name in ("email", "ncbi_key", "openalex_key"):
        settings[name] = request.form.get(name, "").strip()
    settings["model"] = request.form.get("model", "").strip() or settings_file.DEFAULTS["model"]
    followed, followed_before = (set(settings_file.followed_authors(each)) for each in (settings, before))
    if settings != before:
        settings_file.save(settings)
        with db.connect() as conn:
            if settings["categories"] != before["categories"] or followed != followed_before:
                ingest.recheck(conn, settings)
            if ranked_by(settings) != ranked_by(before):
                db.mark_stale(conn)
    with db.connect() as conn:
        stale = db.get_meta(conn, "stale", "1") == "1"
    fetch = (followed - followed_before or set(settings["categories"]) - set(before["categories"])
             or set(settings["pubmed_queries"]) - set(before["pubmed_queries"]) or settings["look_back_days"] > before["look_back_days"])
    return jsonify(version=settings_version(settings_file.load()), stale=stale, fetch=bool(fetch), colors={tab["id"]: tab["color"] for tab in tabs})


@app.get("/journals/search")
def search_journals():
    try:
        return jsonify(journals=crossref.find_journals(request.args["q"], settings_file.load()))
    except SourceError as error:
        return jsonify(error=str(error))


@app.get("/authors/search")
def search_authors():
    try:
        return jsonify(authors=openalex.find_authors(request.args["q"].strip(), settings_file.load()))
    except SourceError as error:
        return jsonify(error=str(error))


@app.post("/journals")
def change_journals():
    """Body: {"add": [{name, issns}]}, {"remove": first ISSN} or {"starter": true}."""
    data, settings = request.get_json(), settings_file.load()
    if data.get("starter"):
        settings_file.add_journals(settings, settings_file.STARTER_JOURNALS)
    settings_file.add_journals(settings, [{"name": str(j["name"]), "issns": list(j["issns"])} for j in data.get("add", [])])
    settings["journals"] = [j for j in settings["journals"] if ingest.journal_key(j) != data.get("remove")]
    settings_file.save(settings)
    with db.connect() as conn:
        ingest.recheck(conn, settings)
    return jsonify(journals=settings["journals"])
