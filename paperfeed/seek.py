"""The Seek page: how a paper scores in each tab, and why the feed did or did not show it."""
import json
import math
import re
import threading
import unicodedata
from datetime import date

from paperfeed import db, ingest, ranking, settings as settings_file, versions
from paperfeed.sources import biorxiv, crossref, pubmed
from paperfeed.sources.http import SourceError
from paperfeed.text import clean_doi, find_pmid


def find_stored(conn, doi, pmid):
    """The paper with this ID if it is already in the archive, which is everything ever fetched or imported."""
    field, value = ("doi", doi) if doi else ("pmid", pmid)
    return conn.execute(f"SELECT * FROM papers WHERE {field}=?", (value,)).fetchone()


PLAIN = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "æ": "ae", "œ": "oe", "ı": "i"})
archive = {}                # what index() made last
indexing = threading.Lock()


def words_of(text):
    """The words of a text, lower case and without accents, so that "muller" finds Müller."""
    decomposed = unicodedata.normalize("NFKD", text.casefold().translate(PLAIN))
    return re.findall(r"[^\W_]+", "".join(letter for letter in decomposed if not unicodedata.combining(letter)))


def index(conn):
    """[(paper id, title, [authors, journal and year], date)] of every paper, as words with a space on either side."""
    # Text of stored papers only changes during an update, which adds to `fetches`.
    known = (str(db.data_dir()), *conn.execute("SELECT (SELECT count(*) FROM papers), (SELECT max(id) FROM papers), (SELECT max(id) FROM fetches)").fetchone())
    with indexing:
        if archive.get("known") == known:
            return archive["entries"]
        spaced = lambda text: f" {' '.join(words_of(text))} "
        entries = [(row["id"], spaced(row["title"]), "|".join(spaced(part) for part in (*json.loads(row["authors"]), row["journal"], row["published"][:4])), row["feed_date"])
                   for row in conn.execute("SELECT id, title, authors, journal, published, feed_date FROM papers")]
        archive.update(known=known, entries=entries)
        return entries


def get_ready():
    with db.connect() as conn:
        index(conn)


def search(conn, text, limit=50):
    """(stored papers that have these words in the title, authors, journal or year, best first; how many there are).

    The start of a word is enough, as the last one may still be being typed. Longer searches may miss a word or two (typos).
    """
    words = list(dict.fromkeys(words_of(text)))
    if not words:
        return [], 0
    needed = len(words) if len(words) < 5 else math.ceil(0.8 * len(words))
    phrase, matches = f" {' '.join(words_of(text))}", []
    for paper_id, title, about, day in index(conn):
        found = points = 0
        for word in words:
            start = f" {word}"
            value = 3 if f"{start} " in title or f"{start} " in about else 2 if start in title or start in about else len(word) > 3 and word in title
            found += value > 0
            points += value
        if found >= needed:
            matches.append(((phrase in title or phrase in about, found, points, day), paper_id))
    best = [paper_id for _, paper_id in sorted(matches, reverse=True)[:limit]]
    return [conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone() for paper_id in best], len(matches)


def suggest(conn, reference, limit=8):
    """What to offer while you type: (papers, how many match). A DOI or PubMed ID gives the paper if it is stored."""
    doi = clean_doi(reference)
    pmid = None if doi else find_pmid(reference)
    if doi or pmid:
        stored = find_stored(conn, doi, pmid)
        return ([stored], 1) if stored else ([], 0)
    return search(conn, reference, limit)


def look_up(doi, pmid, settings):
    """Ask each service in turn. One being down should not hide an answer from another."""
    problems = []
    attempts = []
    if doi and doi.startswith(("10.1101/", "10.64898/")):       # bioRxiv's old and current DOI prefixes
        attempts.append(lambda: biorxiv.lookup(doi))
    attempts.append(lambda: pubmed.lookup(settings, doi=doi, pmid=pmid))
    if doi:
        attempts.append(lambda: crossref.lookup(doi, settings))
    for attempt in attempts:
        try:
            paper = attempt()
        except SourceError as error:
            problems.append(str(error))
            continue
        if paper:
            return paper
    if problems:
        raise SourceError("; ".join(problems))
    return None


def diagnose(reference, settings, progress=lambda message: None, paper_id=None):
    """reference: a DOI, link, PubMed ID, or words to search for. paper_id: a stored paper instead, already chosen.

    Returns {"error"}, {"found": papers to choose from} or {"paper_id", "cause", "explanation", "fixes", "ranks"}.

    Each fix is {"value": what apply_fix takes, "label"}. Each rank has the tab and either "filtered" (which filter), "unscored" (why),
    or "score", "shared" (references in common with your picks), "closest" (closest pick's title).
    "rating" is yours: 1, -1, "skip" or 0.
    """
    doi = pmid = None
    with db.connect() as conn:
        if paper_id is not None:
            row = conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
            if row is None:
                return {"error": "That paper is no longer in your archive."}
        else:
            doi = clean_doi(reference)
            pmid = None if doi else find_pmid(reference)
            if not doi and not pmid:
                if re.match(r"\s*(https?://|www\.)", reference):
                    return {"error": "No DOI or PubMed ID found in that link. Paste the DOI from the paper's page."}
                found, total = search(conn, reference)
                if not found:
                    return {"error": "Nothing in your archive matches. To look beyond it, paste a DOI."}
                if len(found) > 1:
                    return {"found": found, "total": total}
                row = found[0]
            else:
                row = find_stored(conn, doi, pmid)
    if row is None:
        try:
            paper = look_up(doi, pmid, settings)
        except SourceError as error:
            return {"error": f"Could not look the paper up. {error}"}
        if paper is None:
            try:
                registered = not doi or crossref.is_registered(doi)
            except SourceError:
                registered = True           # doi.org did not answer, so say only what is known
            if not registered:
                return {"error": f"{doi} isn't registered yet. New papers can take a few days. If the paper is older, check the DOI for typos."}
            return {"error": f"Neither PubMed, Crossref nor bioRxiv has a record for {doi or pmid}."}
        with db.connect() as conn:
            paper_id, _ = ingest.store(conn, {**paper, "source": "import"})
            row = conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()

    with db.connect() as conn:
        cause, explanation, fix = find_cause(conn, row, settings)
    ingest.collect_references(settings, only={row["id"]})
    fixes = [fix] if fix else []
    # A paper in the feed shows the score it has there. Any other is scored now, without touching the feed.
    with db.connect() as conn:
        scores = {}
        for tab_id, ranked in ranking.current_scores(conn).items() if row["status"] == "feed" else ():
            for at in (ranked["ids"] == row["id"]).nonzero()[0]:
                scores[tab_id] = float(ranked["scores"][at]), int(ranked["closest"][at])
    if any(tab["id"] not in scores and not ranking.filtered_by(tab, row) for tab in settings_file.topic_tabs(settings)):
        scores = {**ranking.score_one(row["id"], progress), **scores}
    ranks = []
    with db.connect() as conn:
        records = versions.records_of(conn, row["id"])
        for tab in settings_file.topic_tabs(settings):
            reason = ranking.filtered_by(tab, row)
            about = {"tab": tab, "rating": given(conn, records, tab["id"])}
            if reason:
                kind, term = reason
                ranks.append({**about, "filtered": f"Excluded by \"{term}\"" if term else "Has none of the required terms"})
                if kind == "excluded":
                    fixes.append({"value": f"excluded|{tab['id']}|{term}",
                                  "label": f"Stop excluding \"{term}\" from {tab['name']}"})
            elif tab["id"] in scores:
                score, closest_id = scores[tab["id"]]
                closest = conn.execute("SELECT title FROM papers WHERE id=?", (closest_id,)).fetchone()
                ranks.append({**about, "score": ranking.display_score(score),
                              "closest": closest["title"] if closest else None,
                              "shared": ranking.shared_references(conn, [row["id"]], tab["id"]).get(row["id"], 0)})
            else:
                ranks.append({**about, "unscored": "No score yet: the tab has too little to go by"})
    judged = [place for place in ranks if "unscored" not in place]
    if cause == "ranking" and judged and all("filtered" in place for place in judged):
        cause, explanation = "filter", "It arrived, but your tabs' terms filtered it out."
    elif cause == "ranking" and judged and all(
            place.get("score", 0) < settings_file.cutoff(settings, place["tab"]["id"]) for place in judged):
        explanation += " It scores below the cutoff everywhere, so it is listed under Below cutoff."
    return {"paper_id": row["id"], "cause": cause, "explanation": explanation, "fixes": fixes, "ranks": ranks}


def given(conn, records, tab_id):
    """How a paper was rated in a tab, by any of its records: 1, -1, "skip" or 0."""
    for record in records:
        rating = conn.execute("SELECT rating FROM ratings WHERE paper_id=? AND tab_id=?", (record, tab_id)).fetchone()
        if rating:
            return rating["rating"]
    skipped = any(conn.execute("SELECT 1 FROM skipped WHERE paper_id=? AND tab_id=?", (record, tab_id)).fetchone() for record in records)
    return "skip" if skipped else 0


def find_cause(conn, row, settings):
    if row["status"] == "feed":
        skipped = {tab_id for tab_id, in conn.execute("SELECT tab_id FROM skipped WHERE paper_id=?", (row["id"],))}
        names = [tab["name"] for tab in settings_file.topic_tabs(settings) if tab["id"] in skipped]        # author tabs still list it, as seen
        if names:
            return "skipped", f"It was in the feed and you skipped it in {' and '.join(names)}.", {"value": "unskip", "label": "Put it back in the feed"}
        if conn.execute("SELECT 1 FROM ratings WHERE paper_id=?", (row["id"],)).fetchone():
            return "rated", "It was in the feed and you rated it.", None
        return "ranking", f"It is in the feed, dated {row['feed_date']}.", None

    # Judge a paper that never arrived as if its natural source had delivered it.
    judged = dict(row)
    preprint = row["kind"] == "preprint"
    if row["status"] == "imported":
        judged["sources"] = "biorxiv" if preprint else "pubmed"
    reason = ingest.drop_reason(judged, settings)
    kind, _, detail = reason.partition(": ")
    if kind == "journal":
        if not row["issns"]:
            return "journal", "It appeared in a venue the feed does not follow, and no ISSN was found to add it by.", None
        return ("journal", f"{detail} is not on your journal list, so the feed never looked there.",
                {"value": "journal", "label": f"Follow {detail}"})
    if kind == "category":
        if not detail:
            return "source", f"It is a preprint from {row['journal'] or 'a server'} that the feed does not cover.", None
        return ("category", f"It was posted in bioRxiv's {detail} category, which you do not follow.",
                {"value": "category", "label": f"Follow bioRxiv {detail}"})
    if kind == "type":
        return "filter", f"It was treated as something other than a research article ({detail}).", None

    source = "biorxiv" if preprint else "pubmed"
    followed = {issn: ingest.journal_key(j) for j in settings["journals"] for issn in j["issns"]}
    keys = [row["category"]] if preprint else [followed[i] for i in row["issns"].split() if i in followed]
    covered = conn.execute("SELECT * FROM coverage WHERE source=? AND key=?", (source, keys[0])).fetchone()
    if covered is None:
        return "not fetched", "Its source is on your list but has not been fetched yet. Run an update.", None
    if row["seen_date"] < covered["start"]:
        return "before", f"It came out before the feed's first day of coverage ({covered['start']}).", None
    if row["seen_date"] >= covered["end"] or covered["end"] < str(date.today()):
        return "not fetched", "It appeared after your last update. Run an update to bring it in.", None
    return ("gap", "Its source is followed and those dates were fetched, but the record did not arrive. It may have been "
            "listed late. If this keeps happening, check Sources in Settings.", None)


def apply_fix(value, row, settings):
    """Changes settings in place; the caller saves them."""
    kind, _, rest = value.partition("|")
    if kind == "journal":
        from paperfeed.settings import add_journals
        add_journals(settings, [{"name": row["journal"], "issns": row["issns"].split()}])
    elif kind == "category" and row["category"] not in settings["categories"]:
        settings["categories"].append(row["category"])
    elif kind == "excluded":
        tab_id, _, term = rest.partition("|")
        for tab in settings["tabs"]:
            if tab["id"] == tab_id:
                tab["excluded_terms"] = [value for value in tab["excluded_terms"] if value != term]
