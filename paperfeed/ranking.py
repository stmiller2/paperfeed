"""Scoring papers. Each tab has its own classifier, trained only on that tab's ratings.

Every paper is described in parts: its meaning, its wording, what it cites and what type of paper it is, whatever its
subject (see features.py). A logistic regression on all of them together learns what sets your picks apart from ordinary
papers and from your rejects. WEIGHTS says how much each part can count, the same for every tab.
A paper without references is judged by the rest, so it does not lose out.

Tabs on neighbouring subjects are also told apart (neighbour_penalty): a paper that looks more like the picks of an
overlapping tab than like this tab's own loses points. The classifier only compares with ordinary papers, so being on
the shared subject would otherwise be enough for a high score in every one of those tabs.

Scores are rescaled so 0 is an ordinary paper and 100 is as good as a typical pick of yours. That makes tabs roughly
comparable, so one cutoff (in the settings) works for most of them. A tab whose picks have little in
common sets a low bar for itself, which is why each tab can have a cutoff of its own. Stored scores can pass 100.
display_score squeezes them into 0 to 100, where a typical pick reads 75.

A rating changes the tab you are rating in at once (refresh): the same calculation as a full ranking, for that tab alone,
kept in memory until the next one. The page decides when to show it: see app.js.

Records of one paper, such as a preprint and its journal version, are treated as one: see versions.py.
"""
import json
import random
import threading
import zlib
from datetime import date, datetime, timedelta

import numpy as np

from paperfeed import db, embed, features, settings as settings_file
from paperfeed.text import has_term
from paperfeed.versions import records_of, shown_instead

LEAST_POOL_DAYS = 120       # rank at least this many days of papers; see pool_days
BACKGROUND_SIZE = 1500      # ordinary papers the picks are compared with
HALF_LIFE_YEARS = 3         # a pick made three years ago counts half as much as one added today
WEIGHTS = {"meaning": 0.285, "distinctive": 0.285, "words": 0.24, "references": 0.14, "paper_type": 0.05}
REJECT_WEIGHT = 0.5         # of all your rejects together, once there are ten. Your picks count 1, ordinary papers 0.5
STRICTNESS = 60             # how closely the classifier follows your ratings; lower is more cautious
NEIGHBOUR_WEIGHT = 45       # points lost per step towards an overlapping tab; 0 stops telling tabs apart
NEIGHBOUR_LIKENESS = 0.65   # tabs overlap when their picks resemble each other this much, as a share of within each tab
NEIGHBOUR_PICKS = 5         # needed in both tabs
SHOW_AT_MOST = 50           # never show more than this many per ranking, however strong the week
# What a score is made of, in the order the columns of a tab's reasons are in
REASONS = ["meaning", "words", "references", "paper_type", "overlap"]
rank_lock = threading.Lock()
ready = {}                  # what prepare() made last
outcomes = {}               # tab id -> (what it was scored with, result), for the papers in `ready`


def pool_days(settings):
    """How far back papers are ranked: a month further than the longest period, so that they do not drop out at its edge."""
    return max(LEAST_POOL_DAYS, settings["look_back_days"] + 30)


def display_score(score):
    """0 is an ordinary paper, 75 a typical pick. Levels off towards 100, so strong papers stay distinguishable."""
    return round(100 * (1 - 0.25 ** (max(score or 0, 0) / 100)))


def explain(points, score):
    """REASONS on the scale you see: whole numbers that add up to the displayed score, or to less when that is 0."""
    total = sum(points)         # the score itself, but for rounding
    shown = 100 * (1 - 0.25 ** (total / 100)) if total > 0 else total * np.log(4)
    parts = np.array(points) * (shown / total if abs(total) > 1e-6 else np.log(4))
    whole = np.floor(parts)
    left = int(round(display_score(score) if score > 0 else shown) - whole.sum())
    for i in np.argsort(whole - parts, kind="stable")[:max(left, 0)]:
        whole[i] += 1
    return [int(part) for part in whole]


def filtered_by(tab, paper):
    """The filter keeping a paper out of a tab: ("excluded", term), ("required", "") or None."""
    if not tab["excluded_terms"] and not tab["required_terms"]:
        return None
    body = f"{paper['title']} {paper['abstract']}"
    lowered = body.lower()
    for term in tab["excluded_terms"]:
        if has_term(term, body, lowered):
            return "excluded", term
    # A title alone is too little to judge by, so title-only papers skip the required terms.
    if tab["required_terms"] and paper["abstract"]:
        if not any(has_term(term, body, lowered) for term in tab["required_terms"]):
            return "required", ""
    return None


def filtered_rows(prepared, tab):
    """Whether each paper is filtered out of the tab. Remembered until its filters or the papers change."""
    terms = tuple(tab["excluded_terms"]), tuple(tab["required_terms"])
    if terms not in prepared["filtered"]:
        prepared["filtered"][terms] = [filtered_by(tab, row) is not None for row in prepared["rows"]]
    return prepared["filtered"][terms]


def age_weight(added):
    try:
        years = (date.today() - date.fromisoformat(added[:10])).days / 365
    except ValueError:
        return 0.5
    return max(0.2, 0.5 ** (max(years, 0) / HALF_LIFE_YEARS))


# ---------- one tab's classifier ----------

def side_by_side(parts, rows):
    """The parts of these papers as one row each, every part weighing what WEIGHTS says."""
    return features.unit(np.hstack([part[rows] * np.sqrt(WEIGHTS[name]) for name, part in parts.items()]))


def judge(parts, coefficients):
    """What each part adds to the classifier's verdict on every paper: {part: points}, before the intercept."""
    added, length, start = {}, 0, 0
    for name, part in parts.items():
        end = start + part.shape[1]
        added[name] = part @ (coefficients[start:end] * np.sqrt(WEIGHTS[name])).astype(part.dtype)
        length = length + WEIGHTS[name] * np.einsum("ij,ij->i", part, part)
        start = end
    return {name: each / np.sqrt(np.maximum(length, 1e-12)) for name, each in added.items()}


def score_tab(parts, papers, order, positive_rows, positive_weights, negative_rows, description_row=None, aside=()):
    """(reasons for the score of each paper, a function that gives them for other papers).

    parts: see features.py. The first `papers` rows are papers, and any after them are tab descriptions. order: the
    papers in a fixed random order, from which the ordinary ones to compare with are taken. aside: rows that are neither
    rated nor ordinary papers.
    """
    ordinary = np.ones(papers, dtype=bool)
    ordinary[np.r_[positive_rows, negative_rows, aside].astype(int)] = False
    pool = np.flatnonzero(ordinary) if ordinary.any() else np.arange(papers)
    background = order[ordinary[order]][:BACKGROUND_SIZE]
    n_picks, n_background, n_negative = len(positive_rows), len(background), len(negative_rows)
    if description_row is not None:     # the tab's description acts as one more pick, a stronger one early on
        positive_rows = np.r_[positive_rows, description_row].astype(int)
        positive_weights = np.r_[positive_weights, 2.0 if n_picks < 10 else 0.7]
    n_positive = len(positive_rows)
    train = side_by_side(parts, np.r_[positive_rows, background, negative_rows].astype(int))
    labels = np.r_[np.ones(n_positive), np.zeros(n_background + n_negative)]
    compared = slice(n_positive, n_positive + n_background)

    def fit(keep, start=None):
        """The classifier trained with the picks in `keep`, and the average and spread of its verdicts on ordinary papers."""
        weights = np.r_[np.zeros(n_positive), np.full(n_background, 0.5 / max(n_background, 1)),
                        np.full(n_negative, REJECT_WEIGHT / max(n_negative, 10))]
        weights[keep] = positive_weights[keep] / positive_weights[keep].sum()
        coefficients = features.logistic(train, labels, weights, STRICTNESS, start)
        verdicts = features.decide(train[compared] if n_background else train, coefficients)
        return coefficients, verdicts.mean(), verdicts.std() + 1e-9

    def verdict(parts, model):
        """In spreads above an average ordinary paper: ({part: what it adds}, the total)."""
        coefficients, average, spread = model
        added = {name: each / spread for name, each in judge(parts, coefficients).items()}
        return added, sum(added.values()) + (coefficients[-1] - average) / spread

    model = fit(np.arange(n_positive))
    added, total = verdict(parts, model)
    middle = np.median(total[pool])
    held_out = {}                       # how do your own picks score when the classifier has not seen them?
    if n_picks >= 4:
        for fold in np.array_split(np.random.default_rng(0).permutation(n_picks), min(5, n_picks)):
            unseen = fit(np.setdiff1d(np.arange(n_positive), fold), model[0])
            held_out[tuple(positive_rows[fold])] = verdict({name: part[positive_rows[fold]] for name, part in parts.items()}, unseen)
        typical = np.median(np.concatenate([total for _, total in held_out.values()]))
    else:
        typical = np.quantile(total[:papers], 0.995)
    step = 100 / (max(typical, middle + 1.5) - middle)

    # A part's points say how much more it adds than in an ordinary paper that has it. The first part takes up the rest.
    has = lambda part: np.einsum("ij,ij->i", part, part) > 0.5
    usual = {name: each[pool][has(parts[name][pool])] for name, each in added.items()}
    usual = {name: each.mean() if len(each) else 0 for name, each in usual.items()}

    def reasons(parts, added, total):
        found = {name: step * (added[name] - usual[name] * has(part)) for name, part in parts.items()}
        found["meaning"] = found.pop("distinctive", 0) + found.get("meaning", 0)
        columns = np.column_stack([found.get(name, 0) + np.zeros(len(total)) for name in REASONS])
        columns[:, REASONS.index("meaning" if "meaning" in parts else "words")] += step * (total - middle) - columns.sum(axis=1)
        return columns

    points = reasons(parts, added, total)
    for rows, result in held_out.items():       # so your own picks get an honest score too
        points[list(rows)] = reasons({name: part[list(rows)] for name, part in parts.items()}, *result)
    return points[:papers], lambda others: reasons(others, *verdict(others, model))


def closest_pick(near, picks, others=None):
    """For each paper (or each row of `others`), which of the rows `picks` is most like it, not counting itself. -1 without picks."""
    if not len(picks):
        return np.full(len(near if others is None else others), -1)
    cosine = (near if others is None else others) @ near[picks].T
    if others is None:
        cosine[picks, np.arange(len(picks))] = -2
    return np.where(cosine.max(axis=1) > -2, cosine.argmax(axis=1), -1)


# ---------- tabs on the same subject ----------

def likeness(near, first, second):
    """Mean similarity between the papers of two sets, leaving out a paper paired with itself."""
    cosine, different = near[first] @ near[second].T, first[:, None] != second[None, :]
    return cosine[different].mean() if different.any() else 0


def overlapping_tabs(near, picks):
    """{tab id: ids of the tabs on the same subject}. picks: {tab id: rows of its picks}."""
    picks = {tab_id: rows for tab_id, rows in picks.items() if len(rows) >= NEIGHBOUR_PICKS}
    within = {tab_id: max(likeness(near, rows, rows), 1e-9) for tab_id, rows in picks.items()}
    return {tab_id: [other for other in picks if other != tab_id and likeness(near, picks[tab_id], picks[other])
                     > NEIGHBOUR_LIKENESS * np.sqrt(within[tab_id] * within[other])] for tab_id in picks}


def neighbour_penalty(parts, own_rows, other_rows):
    """(points each paper loses for looking more like picks of overlapping tabs than like this tab's own, a function that
    gives them for other papers).

    A pick in both tabs belongs in own_rows only. Picks of either tab are judged by a model that has not seen them, so
    adding a paper to one tab does not by itself push it out of the other.
    """
    from sklearn.model_selection import StratifiedKFold
    rows = np.r_[own_rows, other_rows]
    labels = np.r_[np.ones(len(own_rows)), np.zeros(len(other_rows))]
    described = side_by_side(parts, rows)

    def fit(kept, start=None):
        balanced = len(kept) / (2 * np.where(labels[kept] == 1, labels[kept].sum(), len(kept) - labels[kept].sum()))
        return features.logistic(described[kept], labels[kept], balanced, 25, start)

    whole = fit(np.arange(len(rows)))
    margin = lambda parts: sum(judge(parts, whole).values()) + whole[-1]
    lost = lambda margin: NEIGHBOUR_WEIGHT * np.clip(-margin, 0, 4)
    margins = margin(parts)
    for kept, unseen in StratifiedKFold(min(5, len(own_rows), len(other_rows)), shuffle=True, random_state=0).split(rows, labels):
        margins[rows[unseen]] = features.decide(described[unseen], fit(kept, whole))
    return lost(margins), lambda others: lost(margin(others))


def read_citations(conn, only=None):
    """Everything the papers cite, or `only` this one, as (paper ids, numbers of the works cited)."""
    rows = conn.execute("SELECT * FROM citations WHERE ? IS NULL OR paper_id = ?", (only, only)).fetchall()
    works = [db.unpack_works(row["works"]) for row in rows]
    ids = np.repeat(np.array([row["paper_id"] for row in rows], dtype=np.int64), [len(each) for each in works])
    return ids, np.concatenate(works) if works else np.array([], dtype=np.int64)


# ---------- all tabs ----------

def rank_if_stale(progress=lambda message: None):
    """Re-rank if papers, ratings or tabs changed. Runs one at a time; a second caller waits."""
    with rank_lock, db.connect() as conn:
        if db.get_meta(conn, "stale", "1") == "0":
            return
        # Cleared first, so a rating made during a long run marks the ranking stale again.
        db.set_meta(conn, "stale", "0")
        conn.commit()
        try:
            results = rank(conn, progress)
            conn.commit()
            start_from(db.get_meta(conn, "ranked"))
            live.clear()
            applied.update({result["tab"]: result for result in results})
        except BaseException:
            conn.rollback()
            db.mark_stale(conn)
            conn.commit()
            raise


def score_one(paper_id, progress=lambda message: None):
    """{tab id: (score, closest pick's id)} for one paper, by your current ratings. Stores nothing, so the feed stays put."""
    with rank_lock, db.connect() as conn:
        settings = settings_file.load()
        prepared, results = score_all(conn, settings, progress)
        results = [result for result in results if result["scores"] is not None]
        if not results:
            return {}
        at = prepared["position"].get(paper_id)
        if at is None:                  # not among the papers ranked, so each tab's classifier judges it by itself
            parts = read_one(conn, prepared, settings, paper_id, progress)
            if parts is None:           # the text model that read the others is gone
                conn.rollback()
                return {}
            judged = {result["tab"]: result["judge"](parts) for result in results}
        else:
            judged = {result["tab"]: (result["scores"][at], result["closest"][at]) for result in results}
        return {tab_id: (float(score), int(closest) or None) for tab_id, (score, closest) in judged.items()}


def prepare(conn, settings, progress):
    """The slow part that ratings do not change: every paper's parts, as features.py describes them.

    Kept in `ready`, and only done again when the papers, their references or the tabs' descriptions changed.
    """
    since = str(date.today() - timedelta(days=pool_days(settings)))
    select = lambda abstract: conn.execute(
        f"""SELECT id, title, {abstract}, status FROM papers WHERE (status='feed' AND feed_date >= ?)
            OR id IN (SELECT paper_id FROM ratings) ORDER BY id""", (since,)).fetchall()
    known = ready_key(settings), select("+abstract")        # still packed, which is enough to see whether it changed
    if ready.get("known") == known:
        add_references(conn, ready)
        return ready
    ready.clear()
    outcomes.clear()
    rows = select("abstract")
    if len(rows) < 5 or not settings_file.topic_tabs(settings):
        return {}
    described = [tab for tab in settings_file.topic_tabs(settings) if tab["description"]]
    texts, descriptions = [embed.paper_text(row) for row in rows], [tab["description"] for tab in described]
    vectors, extra, method = embed.vectors(conn, rows, descriptions, settings["model"], progress)
    progress("Comparing papers")
    words, names, weigh = embed.tfidf(texts)
    ids = np.array([row["id"] for row in rows])
    prepared = {"known": known, "rows": rows, "ids": ids, "position": {row["id"]: i for i, row in enumerate(rows)}, "method": method,
                "words": words, "names": names, "weigh": weigh, "described": descriptions, "wording": None, "filtered": {},
                "order": np.argsort(ids * 2654435761 % 2 ** 32, kind="stable")}     # by ID, so that new papers do not reshuffle it
    place = {}                          # part -> a function that makes it for other texts, from (vectors, texts)
    parts = {}
    if method != embed.TFIDF:
        pool = [i for i, row in enumerate(rows) if row["status"] == "feed"]
        centre = vectors[pool].mean(axis=0) if pool else 0
        place["meaning"] = lambda vectors, texts: features.unit(vectors - centre)
        parts["meaning"] = place["meaning"](vectors, texts)
        parts["distinctive"], adjusted = features.adjust(vectors, pool)
        place["distinctive"] = lambda vectors, texts: adjusted(vectors)
        learn_from = place["meaning"]
    else:
        learn_from = lambda vectors, texts: wording(prepared)[1](texts)
    parts["paper_type"], judge_type = features.paper_types(learn_from(vectors, texts), texts)
    place["paper_type"] = lambda vectors, texts: judge_type(learn_from(vectors, texts), texts)
    prepared["place"] = place
    prepared["descriptions"] = {tab["id"]: len(rows) + i for i, tab in enumerate(described) if method != embed.TFIDF or weigh([tab["description"]]).nnz}
    prepared["parts"] = {name: np.vstack([part, place[name](extra, descriptions)]) if descriptions else part for name, part in parts.items()}
    add_references(conn, prepared)
    ready.update(prepared)
    return ready


def add_references(conn, prepared):
    """Reference lists arrive apart from the papers, and are never changed or removed, so counting them is enough."""
    count = conn.execute("SELECT count(*) FROM citations WHERE paper_id IN (SELECT value FROM json_each(?))",
                         (json.dumps(list(prepared["position"])),)).fetchone()[0]
    if prepared.get("reference_count") == count:
        return
    outcomes.clear()
    matrix, make_rows = features.reference_matrix(read_citations(conn), prepared["ids"])
    size = len(prepared["ids"]) + len(prepared["described"])
    if matrix is None:
        part, prepared["cite"] = np.zeros((size, 1), dtype=np.float32), lambda cited: np.zeros((1, 1), dtype=np.float32)
    else:
        found, place = features.condensed(matrix)
        part = np.vstack([found, np.zeros((size - len(found), found.shape[1]), dtype=np.float32)])
        prepared["cite"] = lambda cited: place(make_rows(np.zeros(len(cited), dtype=int), cited, 1))
    prepared["parts"]["references"], prepared["reference_count"] = part, count


def wording(prepared):
    """(the words part, for the papers and the descriptions below them, a function that makes it for other texts)"""
    if not prepared["wording"]:
        found, place = features.condensed(prepared["words"])
        read = lambda texts: place(prepared["weigh"](texts))
        prepared["wording"] = np.vstack([found, read(prepared["described"])]) if prepared["described"] else found, read
    return prepared["wording"]


def read_one(conn, prepared, settings, paper_id, progress):
    """The parts of a paper that is not among those ranked, except its words. None without the text model."""
    row = conn.execute("SELECT id, title, abstract FROM papers WHERE id=?", (paper_id,)).fetchone()
    vectors, texts = None, [embed.paper_text(row)]
    if prepared["method"] != embed.TFIDF:
        vectors = embed.vectors(conn, [row], [], settings["model"], progress)[0]
        if vectors is None:
            return None
    return {"texts": texts, **{name: make(vectors, texts) for name, make in prepared["place"].items()},
            "references": prepared["cite"](read_citations(conn, paper_id)[1])}


def counted_parts(prepared):
    """The parts that count, for the papers and the descriptions below them, and the same for one other paper (see read_one)."""
    words, read = wording(prepared)
    counted = [name for name in WEIGHTS if name in {"words", *prepared["parts"]}]
    choose = lambda parts, words: {name: words if name == "words" else parts[name] for name in counted}
    return choose(prepared["parts"], words), lambda one: choose(one, read(one["texts"]))


def closeness(prepared):
    """What tells which papers are most alike: their meaning, or their words without the text model."""
    return prepared["parts"]["distinctive"] if "distinctive" in prepared["parts"] else wording(prepared)[0]


def score_one_tab(conn, prepared, tab, overlapping, picks):
    """{"tab", "scores", "closest" (ids of the closest picks, 0 for none), "reasons", "judge"}, the first three by paper, with
    None as scores if there is nothing to go by. judge gives (score, closest pick) for what read_one() returns."""
    tab_id, position = tab["id"], prepared["position"]
    rated, aside = one_per_paper(conn, prepared, tab_id)
    positive = np.array([row["paper_id"] for row in rated if row["rating"] == 1], dtype=int)
    positive_rows = np.array([position[paper_id] for paper_id in positive], dtype=int)
    negative_rows = np.array([position[row["paper_id"]] for row in rated if row["rating"] == -1], dtype=int)
    description_row = prepared["descriptions"].get(tab_id)
    if not len(positive) and description_row is None:
        return {"tab": tab_id, "scores": None}
    weights = np.array([age_weight(row["added"]) for row in rated if row["rating"] == 1])
    others = [picks[other] for other in overlapping.get(tab_id, [])]
    only_others = np.setdiff1d(np.concatenate(others), positive_rows) if others else np.array([], dtype=int)

    # Rating a paper changes one tab, perhaps a few. The rest come out as they did last time.
    given = [part.tobytes() for part in (positive_rows, weights, negative_rows, only_others, aside)]
    if outcomes.get(tab_id, [None])[0] == given:
        return outcomes[tab_id][1]
    parts, parts_of = counted_parts(prepared)
    size, near = len(prepared["rows"]), closeness(prepared)
    reasons, judge_text = score_tab(parts, size, prepared["order"], positive_rows, weights, negative_rows, description_row, aside)
    lost_by = lambda one: 0
    if len(only_others) >= NEIGHBOUR_PICKS:
        lost, lost_by = neighbour_penalty(parts, positive_rows, only_others)
        reasons[:, REASONS.index("overlap")] = -lost[:size]
    ids = np.r_[positive, 0]            # -1, for none, gives the 0 at the end

    def judge_one(one):
        own = parts_of(one)
        likeness_part = own["distinctive"] if "distinctive" in own else wording(prepared)[1](one["texts"])
        return judge_text(own).sum() - np.sum(lost_by(own)), ids[closest_pick(near, positive_rows, likeness_part)[0]]

    result = {"tab": tab_id, "scores": reasons.sum(axis=1), "closest": ids[closest_pick(near[:size], positive_rows)], "reasons": reasons, "judge": judge_one}
    outcomes[tab_id] = given, result
    return result


def one_per_paper(conn, prepared, tab_id):
    """(a tab's rated papers, rows left out). A preprint and its journal version count once, or each would be the other's
    closest pick and the pair would weigh double."""
    position, shown, chosen = prepared["position"], prepared["shown"], {}
    rows = [row for row in conn.execute("SELECT * FROM ratings WHERE tab_id=?", (tab_id,)) if row["paper_id"] in position]
    for row in sorted(rows, key=lambda row: (-row["rating"], shown.get(row["paper_id"]) != row["paper_id"], row["paper_id"])):
        chosen.setdefault(shown.get(row["paper_id"], row["paper_id"]), row["paper_id"])
    kept = set(chosen.values())
    others = [paper_id for paper_id, main in shown.items() if main in chosen and paper_id not in kept and paper_id in position]
    return [row for row in rows if row["paper_id"] in kept], np.array([position[paper_id] for paper_id in others], dtype=int)


def compare_tabs(conn, prepared, settings):
    """({tab id: overlapping tabs}, {tab id: rows of its picks})"""
    position = prepared["position"]
    prepared["shown"] = shown_instead(conn)
    picks = {tab["id"]: np.array([position[row["paper_id"]] for row in one_per_paper(conn, prepared, tab["id"])[0] if row["rating"] == 1], dtype=int)
             for tab in settings_file.topic_tabs(settings)}
    return overlapping_tabs(closeness(prepared), picks), picks


def score_all(conn, settings, progress):
    """Returns prepare()'s result and what score_one_tab gives for each tab."""
    prepared = prepare(conn, settings, progress)
    if not prepared:
        return prepared, []
    overlapping, picks = compare_tabs(conn, prepared, settings)
    results = []
    for tab in settings_file.topic_tabs(settings):
        progress(f"Ranking {tab['name']}")
        results.append(score_one_tab(conn, prepared, tab, overlapping, picks))
    return prepared, results


def ready_key(settings):
    return str(db.data_dir()), settings["model"], tuple((tab["id"], tab["description"]) for tab in settings_file.topic_tabs(settings))


def warm(score=True):
    """Prepare while you read, so that the first rating, re-ranking and map are fast too. Stores no scores."""
    import sklearn.cluster, sklearn.model_selection       # slow to load, and needed later
    with rank_lock, db.connect() as conn:
        settings = settings_file.load()
        if score:
            score_all(conn, settings, lambda message: None)
        else:
            prepared = prepare(conn, settings, lambda message: None)
            if prepared:
                wording(prepared)


# ---------- between full rankings ----------

live = {}                   # tab id -> its ranking with your latest ratings, in the form read_scores() returns
applied = {}                # tab id -> the result of score_one_tab() that its ranking shows
state = {"of": None, "count": 0}        # the full ranking that `live` builds on, and how often `live` changed


def version():
    """Changes whenever what the feed or the Map shows may have changed."""
    return db.version(), state["count"]


def knows(paper_id):
    """Whether a rating of this paper can be applied without preparing everything again."""
    return paper_id in ready.get("position", {})


def refresh(tab_ids, wait=True):
    """Bring tabs up to date with your ratings. No scores are stored: the ratings are, and those give the same result.

    Which papers take part was decided by the last full ranking. While the app is still preparing, or with wait=False
    while it is ranking, the tabs stay as they are.
    """
    if not ready:
        return
    with db.connect() as conn:
        if db.get_meta(conn, "stale", "1") == "0":
            return
    if not rank_lock.acquire(timeout=5 if wait else 0):
        return
    try:
        with db.connect() as conn:
            settings, ranked = settings_file.load(), db.get_meta(conn, "ranked")
            if not ranked or not ready or ready["known"][0] != ready_key(settings):
                return
            start_from(ranked)
            overlapping, picks = compare_tabs(conn, ready, settings)
            ids, now = ready["ids"], None
            for tab in [tab for tab in settings_file.topic_tabs(settings) if tab["id"] in tab_ids]:
                tab_id, result = tab["id"], score_one_tab(conn, ready, tab, overlapping, picks)
                if result is applied.get(tab_id) or result["scores"] is None:
                    continue
                now = current_scores(conn) if now is None else now
                kept = np.isin(ids, now[tab_id]["ids"]) if tab_id in now else ~np.array(filtered_rows(ready, tab))
                scores = result["scores"][kept]
                live[tab_id] = {"ids": ids[kept], "closest": result["closest"][kept], "scores": steady(ids[kept], scores, now.get(tab_id)),
                                "points": np.where(scores[:, None] > 0, result["reasons"][kept], 0)}
                applied[tab_id] = result
                state["count"] += 1
    finally:
        rank_lock.release()


def start_from(ranked):
    """Forget what builds on an earlier full ranking, or on another database."""
    if state["of"] != (db.data_dir(), ranked):
        live.clear()
        applied.clear()
        state.update(of=(db.data_dir(), ranked), count=state["count"] + 1)


def steady(ids, scores, before):
    """The new scores, except where the number you see stays the same. Then the exact score stays too, so that papers do
    not trade places over a difference you cannot see."""
    if before is None:
        return scores
    order = np.argsort(before["ids"])
    at = np.searchsorted(before["ids"][order], ids).clip(max=len(order) - 1)
    known, old = before["ids"][order][at] == ids, before["scores"][order][at]
    shown = lambda values: np.round(100 * (1 - 0.25 ** (np.maximum(values, 0) / 100)))
    return np.where(known & (shown(old) == shown(scores)) & ((old > 0) == (scores > 0)), old, scores)


def current_scores(conn):
    """read_scores(), with the tabs you have rated in since then brought up to date."""
    fresh = live if state["of"] == (db.data_dir(), db.get_meta(conn, "ranked")) else {}
    return {**read_scores(conn, without=fresh), **fresh}


# ---------- a full ranking ----------

def rank(conn, progress):
    settings = settings_file.load()
    tabs = settings_file.topic_tabs(settings)
    prepared, results = score_all(conn, settings, progress)
    if not results:
        return []
    ids, now = prepared["ids"], current_scores(conn)
    conn.execute(f"DELETE FROM rankings WHERE tab_id NOT IN ({','.join('?' * len(tabs))})", [tab["id"] for tab in tabs])
    for tab, result in zip(tabs, results):
        tab_id, scores = tab["id"], result["scores"]
        if scores is None:
            conn.execute("DELETE FROM rankings WHERE tab_id=?", (tab_id,))
            continue
        kept = ~np.array(filtered_rows(prepared, tab))
        store_scores(conn, tab_id, ids[kept], steady(ids[kept], scores[kept], now.get(tab_id)), result["closest"][kept], result["reasons"][kept])
    drop_unused(conn, settings)
    db.set_meta(conn, "ranked", datetime.now().isoformat(timespec="seconds"))
    return results


def store_scores(conn, tab_id, ids, scores, closest, reasons):
    conn.execute("INSERT INTO rankings VALUES (?,?) ON CONFLICT(tab_id) DO UPDATE SET scores=excluded.scores",
                 (tab_id, pack_scores(ids, scores, closest, reasons)))


def pack_scores(ids, scores, closest, reasons):
    """A tab's ranking as compressed bytes. closest: ids of the closest picks, 0 for none. reasons: kept for scores above 0.

    Like values together, and of those all first bytes together, compress best.
    """
    scores = np.asarray(scores, dtype="<f4")
    columns = [np.diff(ids, prepend=0).astype("<i4"), scores, np.asarray(closest, dtype="<i4"), pack_points(reasons)[scores > 0].T.ravel()]
    by_byte = [column.view(np.uint8).reshape(len(column), -1).T.tobytes() for column in map(np.ascontiguousarray, columns)]
    return len(scores).to_bytes(4, "little") + zlib.compress(b"".join(by_byte), 4)


def read_scores(conn, without=()):
    """The last full ranking: {tab id: {"ids", "scores", "closest", "points" (a row of REASONS each, 0 where the score is)}}"""
    found = {}
    for tab_id, packed in conn.execute("SELECT * FROM rankings WHERE tab_id NOT IN (SELECT value FROM json_each(?))", (json.dumps(list(without)),)):
        count, data = int.from_bytes(packed[:4], "little"), np.frombuffer(zlib.decompress(packed[4:]), dtype=np.uint8)
        ids, scores, closest = (data[4 * count * i:4 * count * (i + 1)].reshape(4, count).T.ravel().view(kind)
                                for i, kind in enumerate(("<i4", "<f4", "<i4")))
        points = np.zeros((count, len(REASONS)))
        points[scores > 0] = data[12 * count:].reshape(2, -1).T.ravel().view("<i2").reshape(len(REASONS), -1).T / 10
        found[tab_id] = {"ids": np.cumsum(ids), "scores": scores.astype(float), "closest": closest, "points": points}
    return found


def pack_points(reasons):
    """REASONS to one decimal, as whole numbers."""
    return np.clip(np.round(np.asarray(reasons) * 10), -32767, 32767).astype("<i2")


def drop_unused(conn, settings):
    """Delete what can be made again and is no longer read: vectors and reference lists of papers past pool_days
    that are not rated. The papers themselves stay, so Seek finds them and they are not taken for new."""
    since = str(date.today() - timedelta(days=pool_days(settings)))
    needed = "SELECT id FROM papers WHERE status='feed' AND feed_date >= ? UNION SELECT paper_id FROM ratings"
    for table in ("vectors", "citations"):
        conn.execute(f"DELETE FROM {table} WHERE paper_id NOT IN ({needed})", (since,))
    # Forgetting that references were looked up lets them be fetched again if the paper is rated.
    conn.execute(f"DELETE FROM checked WHERE what='refs' AND paper_id NOT IN ({needed})", (since,))


# ---------- reading the ranking ----------

remembered = {}             # what feed_papers() returned last, for each period, with the version of the database it is from


def feed_papers(conn, settings, days):
    """The period's papers, each with its scores, closest picks and ratings by tab, the tabs it was skipped in, and "by":
    which of the authors that a tab follows wrote it.

    Only what ordering them takes; with_details() adds the rest. The period counts back from the last ranking, not from
    today, so papers do not come and go at midnight. The result is shared, so do not change it.
    """
    asked = version(), [tab["id"] for tab in settings["tabs"]]
    if conn.in_transaction or remembered.get(days, [None])[0] != asked:
        found = find_new_papers(conn, settings, days)
        if conn.in_transaction:         # it may contain changes that are not final yet
            return found
        remembered[days] = asked, found
    return remembered[days][1]


def period_start(conn, days):
    ranked = db.get_meta(conn, "ranked")
    return str((date.fromisoformat(ranked[:10]) if ranked else date.today()) - timedelta(days=days))


def count_scanned(papers, tab_id):
    """How many of feed_papers() a tab looked at: those its terms let through, or everything by its authors. Rated ones too."""
    return sum(tab_id in paper["scores"] or tab_id in paper["by"] for paper in papers)


def papers_by(conn, tab):
    """{paper id: names of the tab's authors who wrote it}, with each paper as the record that is shown."""
    shown, found = shown_instead(conn), {}
    for author in tab["authors"] or []:
        for paper_id, in conn.execute("SELECT paper_id FROM written_by WHERE author_id=?", (author["id"],)):
            names = found.setdefault(shown.get(paper_id, paper_id), [])
            if author["name"] not in names:
                names.append(author["name"])
    return found


def find_new_papers(conn, settings, days):
    ranked, since, tab_ids = db.get_meta(conn, "ranked"), period_start(conn, days), [tab["id"] for tab in settings["tabs"]]
    shown, rankings = shown_instead(conn), current_scores(conn)
    papers = {paper_id: {"id": paper_id, "ranked": ranked, "scores": {}, "closest": {}, "ratings": {}, "skipped": set(), "by": {}}
              for paper_id, in conn.execute("SELECT id FROM papers WHERE status='feed' AND feed_date >= ? ORDER BY feed_date, id", (since,))
              if shown.get(paper_id, paper_id) == paper_id}
    for tab_id in [tab_id for tab_id in tab_ids if tab_id in rankings]:
        for paper_id, score, closest in zip(*(rankings[tab_id][column].tolist() for column in ("ids", "scores", "closest"))):
            if paper_id in papers:
                paper = papers[paper_id]
                paper["scores"][tab_id] = score
                paper["closest"][tab_id] = closest

    for tab in settings["tabs"]:
        for paper_id, names in papers_by(conn, tab).items():
            if paper_id in papers:
                papers[paper_id]["by"][tab["id"]] = names
    for paper_id, ratings in all_ratings(conn).items():
        if paper_id in papers:
            papers[paper_id]["ratings"] = {tab_id: rating for tab_id, rating in ratings.items() if tab_id in tab_ids}
    for paper_id, tab_id in conn.execute("SELECT paper_id, tab_id FROM skipped"):
        if shown.get(paper_id, paper_id) in papers:
            papers[shown.get(paper_id, paper_id)]["skipped"].add(tab_id)
    return [paper for paper in papers.values() if paper["scores"] or paper["by"]]


def all_ratings(conn):
    """{paper id: {tab id: rating}}, with each paper as the record that is shown. Rating one record of a paper counts for its
    other records too, and a record's own rating goes before that of another."""
    shown, found = shown_instead(conn), {}
    rated = conn.execute("SELECT paper_id, tab_id, rating FROM ratings").fetchall()
    for paper_id, tab_id, rating in sorted(rated, key=lambda row: row[0] not in shown or shown[row[0]] == row[0]):
        found.setdefault(shown.get(paper_id, paper_id), {})[tab_id] = rating
    return found


def with_details(conn, papers):
    """The same papers with everything known about them, and the date of the preprint if there was one."""
    marks = ",".join("?" * len(papers))
    full = {row["id"]: dict(row) for row in conn.execute(
        f"""SELECT p.*, (SELECT pre.feed_date FROM papers pre WHERE p.kind='journal' AND pre.published_doi = p.doi
            AND pre.kind='preprint' LIMIT 1) AS preprint_date FROM papers p WHERE p.id IN ({marks})""", [paper["id"] for paper in papers])}
    for paper_id, main in shown_instead(conn).items():
        if main in full and paper_id != main and conn.execute("SELECT saved FROM papers WHERE id=?", (paper_id,)).fetchone()[0]:
            full[main]["saved"] = 1
    return [{**full[paper["id"]], **paper} for paper in papers]


def is_rated(paper, tab_id):
    return tab_id in paper["skipped"] or tab_id in paper["ratings"]


def tab_view(papers, settings, tab_id):
    """One tab's share of feed_papers() that you have not rated yet, best first.

    Returns {"papers", "above" (how many reach the cutoff), "shown" (how many of those the page lists), "wildcards", "skipped"}.
    A tab that follows authors has everything by them, the latest first, and lists what you skipped there apart.
    """
    if tab_id not in [tab["id"] for tab in settings_file.topic_tabs(settings)]:
        found = [paper for paper in reversed(papers) if tab_id in paper["by"]]
        placed = [paper for paper in found if not is_rated(paper, tab_id)]
        return {"papers": placed, "above": len(placed), "shown": min(len(placed), SHOW_AT_MOST), "wildcards": [],
                "skipped": [paper for paper in found if tab_id in paper["skipped"]]}
    placed = sorted([p for p in papers if tab_id in p["scores"] and not is_rated(p, tab_id)], key=lambda p: -p["scores"][tab_id])
    top, cutoff = 0, settings_file.cutoff(settings, tab_id)
    while top < len(placed) and display_score(placed[top]["scores"][tab_id]) >= cutoff:
        top += 1
    # Wildcards: better than ordinary but below the cutoff, where the model is least certain. Each paper's lot holds until the
    # next full ranking, so rating one brings in another and leaves the rest.
    draw = {p["id"]: random.Random(f"{p['ranked']} {tab_id} {p['id']}").random()
            for p in [p for p in placed[top:] if p["scores"][tab_id] > 0][:100]}
    drawn = sorted(draw, key=draw.get)[: settings["wildcards"]]
    return {"papers": placed, "above": top, "shown": min(top, SHOW_AT_MOST), "wildcards": [p for p in placed if p["id"] in drawn], "skipped": []}


def count_to_rate(papers, settings):
    """How many papers each tab has to rate, for the badges."""
    return {tab["id"]: tab_view(papers, settings, tab["id"])["above"] for tab in settings["tabs"]}


def list_rated(conn, tab_id, rating):
    """A tab's picks (1) or rejects (-1), including imported ones, the latest first.

    By rowid, the order they were made in: `added` has no time of day, and for imports it is the date from Zotero.
    """
    shown = shown_instead(conn)
    rated = [paper_id for paper_id, in conn.execute("SELECT paper_id FROM ratings WHERE rating=? AND tab_id=? ORDER BY rowid DESC", (rating, tab_id))]
    # Two records of one paper are listed once, as the one the feed would show if that is rated, else as the latest.
    among, chosen = set(rated), {}
    for paper_id in rated:
        main = shown.get(paper_id, paper_id)
        chosen.setdefault(main, main if main in among else paper_id)
    papers = {row["id"]: row for row in conn.execute(
        "SELECT * FROM papers WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(list(chosen.values())),))}
    ratings = all_ratings(conn)
    return [{**papers[paper_id], "ratings": ratings[main]} for main, paper_id in chosen.items()]


def shared_references(conn, paper_ids, tab_id):
    """{paper id: how many references it shares with the tab's picks}, counting a cited pick as one."""
    read = lambda query, value: {row["paper_id"]: db.unpack_works(row["works"]).tolist() for row in conn.execute(
        f"SELECT * FROM citations WHERE paper_id IN ({query})", (value,))}
    citing = {}                         # work -> the picks that cite it
    for pick, works in read("SELECT paper_id FROM ratings WHERE tab_id=? AND rating=1", tab_id).items():
        for work in works:
            citing.setdefault(work, set()).add(pick)
    shared = {paper_id: sum(bool(citing.get(work, set()) - {paper_id}) for work in works)
              for paper_id, works in read("SELECT value FROM json_each(?)", json.dumps(list(paper_ids))).items()}
    return {paper_id: count for paper_id, count in shared.items() if count}


def in_each_tab(conn, settings, paper_id):
    """How a paper does in every tab: [{"tab", "rating" (1, -1, "skip" or 0), "score" (None if it has none), "closest" (closest pick's title), "shared", "filtered", "by"}].

    A tab that follows authors takes part only if they wrote it, or you rated it there. "by" has their names."""
    paper = conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
    records = records_of(conn, paper_id)
    ratings = {tab_id: "skip" for record in records for tab_id, in conn.execute("SELECT tab_id FROM skipped WHERE paper_id=?", (record,))}
    for record in sorted(records, key=lambda record: record == paper_id):       # its own rating goes before that of another record
        ratings |= {tab_id: rating for tab_id, rating in conn.execute("SELECT tab_id, rating FROM ratings WHERE paper_id=?", (record,))}
    found = {}
    for tab_id, ranking in current_scores(conn).items():
        for at in np.flatnonzero(ranking["ids"] == paper_id):
            found[tab_id] = float(ranking["scores"][at]), int(ranking["closest"][at])
    topical = settings_file.topic_tabs(settings)
    filtered = {tab["id"]: filtered_by(tab, paper) for tab in topical}
    if ready and any(tab["id"] not in found and not filtered[tab["id"]] for tab in topical):       # too old for the feed
        found = {**score_one(paper_id), **found}
    result = []
    for tab in settings["tabs"]:
        tab_id = tab["id"]
        if tab not in topical:
            names = papers_by(conn, tab).get(shown_instead(conn).get(paper_id, paper_id), [])
            if names or tab_id in ratings:
                result.append({"tab": tab, "rating": ratings.get(tab_id, 0), "score": None, "closest": "", "shared": 0, "filtered": False, "by": names})
            continue
        score, closest_id = (None, 0) if filtered[tab_id] else found.get(tab_id, (None, 0))
        closest = conn.execute("SELECT title FROM papers WHERE id=?", (closest_id,)).fetchone()
        result.append({"tab": tab, "rating": ratings.get(tab_id, 0), "score": score, "closest": closest["title"] if closest else "",
                       "shared": shared_references(conn, [paper_id], tab_id).get(paper_id, 0) if score is not None else 0,
                       "filtered": bool(filtered[tab_id]), "by": []})
    return result


BIN = 5                     # points per bar in the Stats panel
ENOUGH_RATED = 10           # picks, and rejects, needed to set a cutoff from them


def best_cutoff(picks, rejects):
    """The displayed score that separates picks from rejects best, or None with too few of either.

    That is where the share of picks above it minus the share of rejects above it is largest (Youden's index), so it does
    not matter that there may be ten times as many rejects. Averaged over 5 points, as single papers make it jump.
    """
    if min(len(picks), len(rejects)) < ENOUGH_RATED:
        return None
    at = np.arange(1, 100)
    share = lambda scores: (np.array(scores)[:, None] >= at).mean(axis=0)
    gain = np.convolve(np.pad(share(picks) - share(rejects), 2, mode="edge"), np.ones(5) / 5, "valid")
    best = at[gain >= gain.max() - 1e-9]
    return int(best[len(best) // 2])


def spread(conn, settings, unrated, tab_id):
    """How a tab's scores are spread, for the Stats panel. unrated: the papers tab_view() lists.

    Your picks and rejects count from any date. Their scores are held out, so this is how well the tab does on papers it
    has not seen. "most": nine in ten picks score at least this, or None with too few picks to say. "best": see best_cutoff().
    """
    ranking, shown = current_scores(conn).get(tab_id), shown_instead(conn)
    known = dict(zip(ranking["ids"].tolist(), ranking["scores"].tolist())) if ranking else {}
    ratings = {}
    for paper_id, rating in conn.execute("SELECT paper_id, rating FROM ratings WHERE tab_id=?", (tab_id,)):
        if paper_id in known:
            ratings[shown.get(paper_id, paper_id)] = rating, display_score(known[paper_id])
    groups = {"picks": [score for rating, score in ratings.values() if rating == 1],
              "rejects": [score for rating, score in ratings.values() if rating == -1],
              "unrated": [display_score(paper["scores"][tab_id]) for paper in unrated]}
    cutoff, picks = settings_file.cutoff(settings, tab_id), sorted(groups["picks"], reverse=True)
    return {"cutoff": cutoff, "bins": {name: np.histogram(scores, range(0, 101, BIN))[0].tolist() for name, scores in groups.items()},
            "count": {name: len(scores) for name, scores in groups.items()},
            "above": {name: sum(score >= cutoff for score in scores) for name, scores in groups.items()},
            "most": picks[int(np.ceil(0.9 * len(picks))) - 1] if len(picks) >= 10 else None,
            "best": best_cutoff(groups["picks"], groups["rejects"])}


def position_of(conn, paper_id, tab_id, score, days=30):
    """Where a paper with this score ranks among recent unrated papers: (rank, out of how many)."""
    since = str(date.today() - timedelta(days=days))
    recent = [other for other, in conn.execute("""SELECT id FROM papers WHERE status='feed' AND feed_date >= ? AND id != ?
                                                  AND id NOT IN (SELECT paper_id FROM ratings)""", (since, paper_id))]
    ranking = current_scores(conn).get(tab_id)
    scores = ranking["scores"][np.isin(ranking["ids"], recent)] if ranking else np.array([])
    return int((scores > score).sum()) + 1, len(scores) + 1
