"""The Map page: each tab as a target, showing where the ranking puts every paper and why.

Distance from the centre is the score, so the cutoff is a ring. Direction is the subtopic: a tab's papers are grouped by
meaning, similar groups sit side by side, and within a group papers lean towards the neighbour they resemble. A paper
that scores in several tabs appears in each.

build_space() is the other view: every paper once, similar ones near each other. That does squeeze everything into two
dimensions (t-SNE), so what is near is meaningful, but gaps and long distances are not.

Scores and reasons are the stored ones, so the page shows what the feed used. Picks are scored by a model that had not
seen them (see ranking.score_tab); rejects are not.
"""
import json
import re
from collections import Counter
from datetime import date, timedelta

import numpy as np
from scipy import sparse

from paperfeed import db, embed, features, ranking, settings as settings_file
from paperfeed.versions import shown_instead

LEAST = 30                  # displayed score below which a paper is left off, unless you rated it
PER_TOPIC = 12              # picks and papers above the cutoff per subtopic, roughly
MOST_TOPICS = 6
FILLER = 0.25               # words this much weaker than a tab's best are not worth showing for a paper
WORDS_LISTED = 12           # words a tab's picks share, most telling first
GAP = 0.03                  # between subtopics, as a share of the circle
REGIONS = (12, 45)          # named areas in the view of all papers, from afar and close up
SCORE_PULL = 1              # how much alike scores count next to alike meaning there. See settle
NEW_AT_MOST = 0.15          # share of papers without a place above which all are placed again
# When a tab is worth a remark. Judgement calls.
FEW_PICKS = 5
QUIET_WEEKS = 4
PICKS_NEEDED, REJECTS_NEEDED = 5, 10
TOLD_APART = 0.75           # chance that a picked paper outscores a rejected one; 0.5 is guessing


def load_papers(conn, settings):
    """Recent papers in the feed, plus everything you rated, each with "scores", "reasons" and "ratings" by tab, and one record per
    paper. Abstracts are left packed: see load_vectors."""
    known = {tab["id"] for tab in settings_file.topic_tabs(settings)}
    since = str(date.today() - timedelta(days=ranking.LEAST_POOL_DAYS))
    shown = shown_instead(conn)
    main = lambda paper_id: shown.get(paper_id, paper_id)
    columns = "id, title, +abstract AS packed, status, doi, pmid, journal, authors, published, seen_date"
    rows = {row["id"]: row for row in conn.execute(f"""SELECT {columns} FROM papers WHERE (status='feed' AND feed_date >= ?)
                                                       OR id IN (SELECT paper_id FROM ratings) ORDER BY id""", (since,))}
    skipped = {(main(paper_id), tab_id) for paper_id, tab_id in conn.execute("SELECT paper_id, tab_id FROM skipped")}
    papers = {paper_id: {**dict(row), "scores": {}, "ratings": {}, "reasons": {}, "skipped": {tab_id for tab_id in known if (paper_id, tab_id) in skipped}}
              for paper_id, row in rows.items() if main(paper_id) == paper_id or main(paper_id) not in rows}
    for paper_id, tab_id, rating in conn.execute("SELECT paper_id, tab_id, rating FROM ratings"):
        paper = papers.get(paper_id) or papers.get(main(paper_id))
        if paper and tab_id in known and paper["ratings"].get(tab_id) != 1:
            paper["ratings"][tab_id] = rating
    for tab_id, ranked in ranking.current_scores(conn).items():
        for paper_id, score, points in zip(ranked["ids"].tolist(), ranked["scores"].tolist(), ranked["points"].tolist()):
            if paper_id in papers and tab_id in known:
                papers[paper_id]["scores"][tab_id] = score
                if score > 0:
                    papers[paper_id]["reasons"][tab_id] = points
    return list(papers.values())


def load_vectors(conn, papers):
    """(papers that have a vector, unit-length vectors, which paper has which word, vocabulary), as the ranking last saw them.

    Never loads the text model.
    """
    with ranking.rank_lock:
        ready = dict(ranking.ready)
    if ready and ready["method"] != embed.TFIDF:         # the ranking has done the work already
        rows = [ready["position"].get(paper["id"]) for paper in papers]
        if all(row is not None and (paper["title"], paper["packed"]) == tuple(ready["known"][1][row])[1:3] for row, paper in zip(rows, papers)):
            if "vocabulary" not in ready:
                ready["vocabulary"] = ranking.ready["vocabulary"] = Vocabulary(ready["rows"], word_presence(ready["words"]), ready["names"])
            return papers, ready["parts"]["distinctive"][rows], word_presence(ready["words"])[rows], ready["vocabulary"]
    papers = [{**paper, "abstract": db.unpack(paper["packed"])} for paper in papers]
    method, vectors = db.get_meta(conn, "method"), None
    if not method.startswith(embed.TFIDF):
        stored = {row["paper_id"]: row["vector"] for row in conn.execute("SELECT * FROM vectors")}
        papers = [paper for paper in papers if paper["id"] in stored]
        if not papers:
            return [], None, None, None
        vectors = embed.restore([stored[paper["id"]] for paper in papers])
        vectors, _ = features.adjust(vectors, [i for i, paper in enumerate(papers) if paper["status"] == "feed"])
    words, names, _ = embed.tfidf([embed.paper_text(paper) for paper in papers])
    if vectors is None:
        vectors = features.unit(features.condense(words, 100))
    present = word_presence(words)
    return papers, vectors, present, Vocabulary(papers, present, names)


# ---------- words ----------

def word_presence(words):
    """1 for each word a paper has, whatever its weight."""
    return sparse.csr_matrix((np.ones(len(words.data), dtype=np.float32), words.indices, words.indptr), shape=words.shape)


def word_share(present, rows):
    """The share of these papers that has each word."""
    return np.asarray(present[rows].mean(axis=0, dtype=np.float64)).ravel()


def word_values(present, positive_rows, everywhere):
    """How much each word tells: common among the picks and rare elsewhere. everywhere: word_share of ordinary papers."""
    picks, size = present[positive_rows], len(positive_rows)
    count = np.bincount(picks.indices, minlength=present.shape[1])
    value, some = np.zeros(present.shape[1]), np.flatnonzero(count >= 2)
    share, everywhere = count[some] / size, everywhere[some]
    excess = np.log((share * size + 0.5 * everywhere + 0.01) / (size + 0.51) / (everywhere + 0.002))
    value[some] = share * np.maximum(excess, 0)
    return value


# ---------- targets ----------

def group(vectors, core):
    """Subtopics: a list of row lists, ordered so that similar ones are neighbours around a circle.

    core: the rows that define them. Other rows join the closest.
    """
    count = int(np.clip(round(len(core) / PER_TOPIC), 1, MOST_TOPICS))
    if count < 2:
        return [np.arange(len(vectors))]
    from sklearn.cluster import KMeans
    labels = KMeans(count, n_init=10, random_state=0).fit(vectors[core]).predict(vectors)
    groups = [np.flatnonzero(labels == label) for label in np.unique(labels)]
    centres = np.array([vectors[rows].mean(axis=0) for rows in groups])
    order, left = [0], set(range(1, len(groups)))
    while left:                         # always step to the most similar one not placed yet
        order.append(max(left, key=lambda other: centres[order[-1]] @ centres[other]))
        left.remove(order[-1])
    return [groups[i] for i in order]


def arrange(vectors, core):
    """Returns (direction of each row as a share of the circle, [(rows, start, end) per subtopic])."""
    groups = group(vectors, core)
    centres = [vectors[rows].mean(axis=0) for rows in groups]
    gap = GAP if len(groups) > 1 else 0
    room = 1 - gap * len(groups)
    # Growing with the square root keeps small subtopics readable.
    share = np.sqrt([len(rows) for rows in groups])
    share = share / share.sum() * room
    turns, slices, start = np.zeros(len(vectors)), [], 0
    for i, rows in enumerate(groups):
        lean = vectors[rows] @ (centres[(i + 1) % len(groups)] - centres[i - 1])
        turns[rows[np.argsort(lean, kind="stable")]] = start + share[i] * (np.arange(len(rows)) + 0.5) / len(rows)
        slices.append((rows, start, start + share[i]))
        start += share[i] + gap
    return turns, slices


class Vocabulary:
    """Picks telling keywords and spells them as authors do."""
    def __init__(self, papers, present, names):
        self.papers, self.columns, self.names, self.spelled = papers, present.tocsc(), names, {}

    def best(self, values, how_many, words=None):
        """The most telling words or phrases, without near repeats ("efflux" next to "efflux pump"). words: their columns."""
        chosen = []
        some = np.flatnonzero(values > 0)
        some = some[np.argsort(-values[some])[:300]]
        columns = some if words is None else words[some]
        phrases = np.array([1.5 if " " in self.names[i] else 1 for i in columns])     # a phrase says more than a word
        for at in np.argsort(-values[some] * phrases, kind="stable"):
            if len(chosen) == how_many:
                break
            name = self.names[columns[at]]
            parts = {part[:5] for part in name.split()}
            if name.replace(" ", "").isdigit() or any(parts & {part[:5] for part in other.split()} for _, other in chosen):
                continue
            chosen.append((columns[at], name))
        return [self.spell(column, name) for column, name in chosen]

    def spell(self, column, name):
        """The commonest spelling in up to 60 papers. The names are lower case, but people read EmrE and high-throughput."""
        if name not in self.spelled:
            pattern = re.compile(r"\b" + r"[\s(/-]+".join(map(re.escape, name.split())) + r"\b", re.I)
            rows = self.columns.indices[self.columns.indptr[column]:self.columns.indptr[column + 1]][:60]
            forms = Counter(re.sub(r"[\s(]+", " ", form) for row in rows for form in pattern.findall(embed.paper_text(self.papers[row])))
            self.spelled[name] = next((form for form, _ in forms.most_common(1)), name)
        return self.spelled[name]


def remarks(tab):
    """What is worth doing something about. Only things you can act on."""
    found = []
    if tab["picks"] < FEW_PICKS:
        found.append(f"Only {tab['picks']} pick{'' if tab['picks'] == 1 else 's'}. Add more: with fewer than {FEW_PICKS} the ranking is mostly guessing.")
    if tab["weeks_fetched"] >= QUIET_WEEKS and not tab["recent"]:
        found.append(f"Nothing above the cutoff in {QUIET_WEEKS} weeks. Its required terms, description or cutoff may be too strict.")
    if tab["told_apart"] is not None and tab["told_apart"] < TOLD_APART:
        found.append("Feed papers you picked here score hardly better than ones you rejected. The ranking has not found what "
                     "you like, so a narrower description or two separate tabs may help more than further ratings.")
    return found


def describe(tab, papers, vectors, present, vocabulary, cutoff, last_day, first_day):
    """One tab's target. papers, vectors and present (words) have the same rows."""
    tab_id = tab["id"]
    score = np.array([ranking.display_score(paper["scores"].get(tab_id, 0)) for paper in papers])
    rating = np.array([paper["ratings"].get(tab_id, 0) for paper in papers])
    scored = np.array([tab_id in paper["scores"] for paper in papers])
    fresh = np.array([paper["status"] == "feed" for paper in papers])
    to_rate = fresh & scored & (score >= cutoff) & (rating == 0) & ~np.array([tab_id in paper["skipped"] for paper in papers])
    # Papers imported for other tabs never reach the feed, so they would only puzzle here.
    rows = np.flatnonzero(scored & ((fresh & (score >= LEAST)) | (rating != 0)))
    picks = np.flatnonzero(rating == 1)

    recurring = np.zeros(present.shape[1])
    if len(picks) >= 2:
        recurring = word_values(present, picks, word_share(present, np.flatnonzero(fresh & (rating == 0))))
    spots, topics = [], []
    if len(rows):
        core = np.flatnonzero((rating[rows] == 1) | (score[rows] >= cutoff))
        turns, slices = arrange(vectors[rows], core)
        share = lambda some: word_share(present, some)
        in_tab = share(rows[core]) if len(core) else np.zeros(present.shape[1])
        anywhere = share(np.arange(len(papers)))
        for members, start, end in slices:
            typical = np.intersect1d(members, core)
            own = share(rows[typical if len(typical) else members])
            # Common here, rarer in the tab's other subtopics, and not a word that every abstract uses
            telling = own * np.minimum(np.log((own + 0.02) / (in_tab + 0.02)) * 2, np.log((own + 0.02) / (anywhere + 0.02)))
            if len(slices) == 1:
                telling = own * recurring
            of = rating[rows[members]]
            topics.append({"name": ", ".join(vocabulary.best(telling, 2)), "start": round(start, 4), "end": round(end, 4),
                           "picks": int((of == 1).sum()), "rejects": int((of == -1).sum()), "to_rate": int(to_rate[rows[members]].sum())})
        likeness = vectors[rows] @ vectors[picks].T if len(picks) else np.zeros((len(rows), 0))
        weakest = FILLER * recurring.max(initial=0)
        for at, row in enumerate(rows):
            paper = papers[row]
            near = [papers[picks[i]]["id"] for i in np.argsort(-likeness[at])[:4] if picks[i] != row][:3]
            found = present.indices[present.indptr[row]:present.indptr[row + 1]]
            matched = np.where(recurring[found] > weakest, recurring[found], 0)
            spots.append({"paper": paper["id"], "turn": round(float(turns[at]), 4), "score": int(score[row]), "rating": int(rating[row]),
                          "to_rate": bool(to_rate[row]), "near": near, "words": vocabulary.best(matched, 6, found),
                          "reasons": ranking.explain(paper["reasons"][tab_id], paper["scores"][tab_id]) if tab_id in paper["reasons"] else None})
    picked, rejected = score[scored & fresh & (rating == 1)], score[scored & fresh & (rating == -1)]
    enough = len(picked) >= PICKS_NEEDED and len(rejected) >= REJECTS_NEEDED
    seen = np.array([(last_day - date.fromisoformat(paper["seen_date"][:10])).days for paper in papers])
    result = {"id": tab_id, "name": tab["name"], "color": tab["color"], "cutoff": cutoff, "picks": len(picks), "to_rate": int(to_rate.sum()),
              "picks_above": int((score[picks] >= cutoff).sum()), "rejects": int((scored & (rating == -1)).sum()),
              "rejects_above": int((scored & (rating == -1) & (score >= cutoff)).sum()),
              "told_apart": float(np.mean((picked[:, None] > rejected) + 0.5 * (picked[:, None] == rejected))) if enough else None,
              "weeks_fetched": ((last_day - first_day).days + 1) // 7, "recent": int((fresh & (score >= cutoff) & (seen < 7 * QUIET_WEEKS)).sum()),
              "words": vocabulary.best(recurring, WORDS_LISTED), "topics": topics, "spots": spots}
    return {**result, "remarks": remarks(result)}


def build(settings):
    """Everything the page draws: {"tabs": targets, "papers": {id: details}, "total"}."""
    empty = {"tabs": [], "papers": {}, "total": 0}
    with db.connect() as conn:
        papers = load_papers(conn, settings)
        papers, vectors, present, vocabulary = load_vectors(conn, papers) if len(papers) >= 20 else ([], None, None, None)
        ranked = db.get_meta(conn, "ranked") or db.get_meta(conn, "last_update")
        first = conn.execute("SELECT min(start) FROM coverage WHERE source != 'links'").fetchone()[0]
    if len(papers) < 20:
        return empty
    last_day = date.fromisoformat(ranked[:10]) if ranked else date.today()
    first_day = date.fromisoformat(first) if first else last_day
    tabs = [describe(tab, papers, vectors, present, vocabulary, settings_file.cutoff(settings, tab["id"]), last_day, first_day) for tab in settings_file.topic_tabs(settings)]
    drawn = {spot["paper"] for tab in tabs for spot in tab["spots"]}
    return {"tabs": tabs, "total": sum(paper["status"] == "feed" for paper in papers),
            "papers": {paper["id"]: details(paper) for paper in papers if paper["id"] in drawn}}


def details(paper):
    return {"title": paper["title"], "journal": paper["journal"], "date": paper["published"] or paper["seen_date"],
            "doi": paper["doi"], "pmid": paper["pmid"], "authors": json.loads(paper["authors"])}


# ---------- all papers ----------

def lay_out(vectors, scores, start=None):
    """A place for each paper, by meaning and by how the tabs score it.

    With meaning alone the tabs smear into each other. Adding the scores raised the share of a pick's neighbours that
    are of its own tab from 47% to 78% in a broad methods tab, while as many truly similar papers stayed neighbours.
    """
    from sklearn.decomposition import PCA
    from sklearn.manifold import TSNE
    main = PCA(min(50, len(vectors) - 1, vectors.shape[1]), random_state=0).fit_transform(vectors)
    main /= np.linalg.norm(main, axis=1).mean() + 1e-12
    pull = SCORE_PULL * (scores / 100) ** 1.5
    if start is None:
        start = PCA(2, random_state=0).fit_transform(main)
    start = (start - start.mean(axis=0)) / start.std(axis=0)[0] * 1e-4
    return TSNE(2, init=start.astype(np.float32), perplexity=min(30, (len(vectors) - 1) / 3), random_state=0,
                max_iter=750).fit_transform(np.hstack([main, pull]))


def settle(conn, papers, vectors, scores, tab_ids):
    """Every paper's place, kept in the database so that the map looks the same from day to day.

    New papers go next to those most like them, which takes no time. Once there are many, or the tabs changed, everything
    is placed again, starting from the old places so that the map stays recognizable.
    """
    known = {row["paper_id"]: (row["x"], row["y"]) for row in conn.execute("SELECT * FROM places")}
    old = np.array([paper["id"] in known for paper in papers])
    places = np.array([known.get(paper["id"], (0, 0)) for paper in papers], dtype=float)
    if old.any() and not old.all():
        likeness = vectors[~old] @ vectors[old].T
        closest = np.argsort(-likeness, axis=1)[:, :3]
        weights = np.take_along_axis(likeness, closest, axis=1).clip(0.01) ** 4
        nearby = places[old][closest]
        # Between its three closest, but drawn to the first, since the others may be far away
        weights[:, 1:] *= np.exp(-np.linalg.norm(nearby[:, 1:] - nearby[:, :1], axis=2) / (0.03 * np.ptp(places[old], axis=0).max() + 1e-9))
        scatter = np.random.default_rng(0).normal(size=(len(nearby), 2)) * 0.004 * np.ptp(places[old], axis=0).max()
        places[~old] = (nearby * weights[:, :, None]).sum(axis=1) / weights.sum(axis=1)[:, None] + scatter
    same_tabs = db.get_meta(conn, "places_for") == " ".join(sorted(tab_ids))
    if (~old).mean() > NEW_AT_MOST or not same_tabs:
        places = lay_out(vectors, scores, places if old.mean() > 0.5 else None)
        places = np.round(places.astype(float), 2)      # as they will be read back
        conn.execute("DELETE FROM places")
        old[:] = False
        db.set_meta(conn, "places_for", " ".join(sorted(tab_ids)))
    if not old.all():
        conn.executemany("INSERT OR REPLACE INTO places VALUES (?,?,?)", [
            (paper["id"], round(float(x), 2), round(float(y), 2)) for paper, (x, y), had in zip(papers, places, old) if not had])
    return places


def name_regions(places, present, vocabulary, count):
    """[{name, x, y}]: areas of the map with the words that set them apart."""
    from sklearn.cluster import KMeans
    count = min(count, len(places) // 20)
    if count < 2:
        return []
    labels = KMeans(count, n_init=3, random_state=0).fit_predict(places)
    anywhere, found = word_share(present, np.arange(len(places))), []
    for label in range(count):
        members = np.flatnonzero(labels == label)
        own = word_share(present, members)
        name = ", ".join(vocabulary.best(own * np.maximum(np.log((own + 0.02) / (anywhere + 0.02)), 0) ** 2, 2))
        x, y = np.median(places[members], axis=0)
        found.append({"name": name, "x": round(float(x), 4), "y": round(float(y), 4)})
    return found


def build_space(settings):
    """Every paper once: {"spots": [[paper, x, y, tab or null, score, kind]], "regions": [from afar, close up], "papers"}.

    x and y run from 0 to 1. kind: 1 pick, -1 reject, 2 to rate, 0 other. tab: whose color it gets.
    """
    tab_ids = [tab["id"] for tab in settings_file.topic_tabs(settings)]
    cutoffs = [settings_file.cutoff(settings, tab_id) for tab_id in tab_ids]
    with db.connect() as conn:
        papers = load_papers(conn, settings)
        papers, vectors, present, vocabulary = load_vectors(conn, papers) if len(papers) >= 20 else ([], None, None, None)
        if len(papers) < 20 or not tab_ids:
            return {"spots": [], "regions": [], "papers": {}}
        scores = np.array([[ranking.display_score(paper["scores"].get(tab_id, 0)) for tab_id in tab_ids] for paper in papers])
        places = settle(conn, papers, vectors, scores, tab_ids)
    places = (places - places.min(axis=0)) / (np.ptp(places, axis=0) + 1e-9)
    spots = []
    for paper, (x, y), row in zip(papers, places, scores):
        ratings = [paper["ratings"].get(tab_id, 0) for tab_id in tab_ids]
        fresh = [paper["status"] == "feed" and tab_id not in paper["skipped"] for tab_id in tab_ids]
        # A pick belongs to the tab it is a pick in, else a paper to the tab that wants it most.
        rank = [((rating == 1) * 2 + (new and rating == 0 and score >= cutoff), score) for new, rating, score, cutoff in zip(fresh, ratings, row.tolist(), cutoffs)]
        best = max(range(len(tab_ids)), key=lambda i: rank[i])
        kind = {2: 1, 1: 2, 0: 0}[int(rank[best][0])]
        if not kind and -1 in ratings:
            kind, best = -1, max((i for i in range(len(tab_ids)) if ratings[i] == -1), key=lambda i: row[i])
        spots.append([paper["id"], round(float(x), 4), round(float(y), 4), tab_ids[best] if kind else None, int(row[best]), kind])
    return {"spots": spots, "regions": [name_regions(places, present, vocabulary, count) for count in REGIONS],
            "papers": {paper["id"]: details(paper) for paper in papers}}
