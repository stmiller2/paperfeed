import json
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta

import pytest

from fake_services import CATEGORIES
from paperfeed import db, features, ingest, ranking, seek, settings as settings_file, text
from paperfeed.sources import crossref, http
from paperfeed.sources.http import SourceError
from paperfeed.web import app, set_rating

app.testing = True          # no background threads


def feed(conn, settings, tab_id, days):
    view = ranking.tab_view(ranking.feed_papers(conn, settings, days), settings, tab_id)
    return {**view, "papers": ranking.with_details(conn, view["papers"]), "wildcards": ranking.with_details(conn, view["wildcards"])}


def get_page(client, path):
    return client.get(path, follow_redirects=True)


def rows(query, *values):
    with db.connect() as conn:
        return conn.execute(query, values).fetchall()


def scores():
    """{(paper id, tab id): score} as last ranked"""
    with db.connect() as conn:
        return {(paper_id, tab_id): score for tab_id, ranked in ranking.read_scores(conn).items()
                for paper_id, score in zip(ranked["ids"].tolist(), ranked["scores"].tolist())}


def paper_row(doi):
    return rows("SELECT * FROM papers WHERE doi=?", doi)[0]


def teach(services, settings, topic, tab, count=8):
    chosen = [p for p in services.papers if p["topic"] == topic and p["day"] < date.today() - timedelta(days=20)][:count]
    with db.connect() as conn:
        for p in chosen:
            paper_id, _ = ingest.store(conn, text.record(doi=p["doi"], title=p["title"], abstract=p["abstract"], source="import"))
            set_rating(conn, paper_id, settings["tabs"][tab]["id"], 1, "import")


# ---------- text ----------

@pytest.mark.parametrize("given, expected", [
    ("https://www.biorxiv.org/content/10.64898/2026.11.28.768704v1.full", "10.64898/2026.11.28.768704"),
    ("https://www.biorxiv.org/content/10.1101/339747v2.full.pdf", "10.1101/339747"),
    ("doi: 10.1101/gad.350979.123.", "10.1101/gad.350979.123"),
    ("https://doi.org/10.1016/S0092-8674(00)81683-9", "10.1016/s0092-8674(00)81683-9"),
    ("https://onlinelibrary.wiley.com/doi/10.1111/jcmm.1234/full", "10.1111/jcmm.1234"),
    ("no identifier", None)])
def test_doi(given, expected):
    assert text.clean_doi(given) == expected


def test_clean():
    assert text.clean("<i>E. coli</i> &amp;amp; p &lt; 0.05") == "E. coli & p < 0.05"
    assert text.clean_abstract("<jats:title>Abstract</jats:title><jats:p>We show.</jats:p>") == "We show."
    assert text.find_pmid("https://pubmed.ncbi.nlm.nih.gov/40000001/") == "40000001"
    assert text.term_pattern("cili*").search("Ciliary beat") and not text.term_pattern("cilia").search("ciliary")


# ---------- updating ----------

def test_update_merges_by_doi(services, settings):
    ingest.run_update()
    window = [p for p in services.papers if p["day"] >= date.today() - timedelta(days=14)]
    expected = [p for p in window if not p["preprint"] or p["category"] in settings["categories"]]
    stored = rows("SELECT * FROM papers")
    assert len(stored) == len(expected)
    both = paper_row(services.paper("centriole", in_pubmed=True)["doi"])
    assert both["sources"] == "crossref pubmed"
    assert both["abstract"].startswith("Results: ") and both["abstract"].endswith("In vivo.")
    assert "Sample Consortium" in both["authors"]
    only_crossref = paper_row(next(p for p in window if not p["preprint"] and not p["in_pubmed"])["doi"])
    assert only_crossref["sources"] == "crossref" and only_crossref["abstract"] == ""
    assert not [r for r in rows("SELECT * FROM fetches") if r["error"]]


def test_abstract_arrives_later(services, settings):
    late = next(p for p in services.papers if not p["preprint"] and not p["in_pubmed"])
    ingest.run_update()
    assert paper_row(late["doi"])["abstract"] == ""
    late["in_pubmed"] = True
    ingest.run_update()
    assert paper_row(late["doi"])["abstract"]


def test_catch_up_and_late_records(services, settings):
    ingest.run_update()
    before = (date.today() - timedelta(days=30)).isoformat()
    with db.connect() as conn:
        conn.execute("DELETE FROM papers")
        conn.execute("UPDATE coverage SET end=?", (before,))
    ingest.run_update()
    assert rows("SELECT min(seen_date) AS day FROM papers")[0]["day"] == str(date.today() - timedelta(days=33))
    # Records dated before the previous update are new to the user, so they enter the feed as of today.
    assert rows("SELECT count(*) AS n FROM papers WHERE seen_date < ? AND feed_date = ?", before, str(date.today()))[0]["n"]


def test_one_source_down(services, settings):
    services.down.add("eutils.ncbi.nlm.nih.gov")
    ingest.run_update()
    assert rows("SELECT count(*) AS n FROM papers WHERE kind='preprint'")[0]["n"] > 0
    assert not rows("SELECT * FROM coverage WHERE source='pubmed'")
    with db.connect() as conn:
        warnings = {entry["name"]: entry["warning"] for entry in ingest.health(conn)}
    assert "503" in warnings["PubMed"] and not warnings["bioRxiv"]
    services.down.clear()
    ingest.run_update()
    assert rows("SELECT * FROM coverage WHERE source='pubmed'")
    assert rows("SELECT count(*) AS n FROM papers WHERE sources LIKE '%pubmed%'")[0]["n"] > 0


def test_silent_failure_is_reported(services, settings):
    services.papers = []
    ingest.run_update()
    with db.connect() as conn:
        assert "No papers returned" in ingest.health(conn)[0]["warning"]


def test_crossref_ignoring_filters_is_an_error():
    items = [{"ISSN": ["0091-6749"], "created": {"date-time": "2002-07-25T00:00:00Z"}}] * 10
    with pytest.raises(SourceError):
        crossref.check_filters(items, {"1548-7091"}, date(2026, 12, 1), date(2026, 12, 7))


def test_filters_can_be_undone(services, settings):
    news = services.paper("ecology", in_pubmed=True)
    news["types"] = ["News"]
    ingest.run_update()
    assert paper_row(news["doi"])["drop_reason"] == "type: News"
    settings["journals"] = settings["journals"][:1]
    with db.connect() as conn:
        ingest.recheck(conn, settings)
    dropped = rows("SELECT * FROM papers WHERE drop_reason LIKE 'journal:%'")
    assert dropped
    settings["journals"] = settings_file.load()["journals"]
    with db.connect() as conn:
        ingest.recheck(conn, settings)
    assert paper_row(dropped[0]["doi"])["status"] == "feed"


def test_each_tab_has_its_own_filters(services, settings):
    first, second = settings["tabs"]
    first["description"] = second["description"] = "Centriole duplication and T-cell cytokine responses"
    first["excluded_terms"], second["required_terms"] = ["cytokine"], ["cytokine"]
    settings_file.save(settings)
    ingest.run_update()
    with db.connect() as conn:
        papers = {tab["id"]: feed(conn, settings, tab["id"], 14)["papers"] for tab in settings["tabs"]}
    assert papers[first["id"]] and not any("cytokine" in p["abstract"].lower() for p in papers[first["id"]])
    assert papers[second["id"]] and all("cytokine" in p["abstract"].lower() or not p["abstract"] for p in papers[second["id"]])
    blocked = next(p for p in papers[second["id"]] if "cytokine" in p["abstract"].lower())
    result = seek.diagnose(blocked["doi"], settings)
    assert result["fixes"] == [{"value": f"excluded|{first['id']}|cytokine", "label": 'Stop excluding "cytokine" from Project'}]
    seek.apply_fix(result["fixes"][0]["value"], blocked, settings)
    assert settings["tabs"][0]["excluded_terms"] == []


def test_old_settings_file_is_understood(services):
    (db.data_dir() / "settings.json").write_text(json.dumps({"weekly_number": 9, "excluded_terms": ["mouse"], "required_terms": [],
        "tabs": [{"id": "a", "name": "A", "description": ""}, {"id": "b", "name": "B", "description": ""}]}))
    loaded = settings_file.load()
    assert [tab["excluded_terms"] for tab in loaded["tabs"]] == [["mouse"], ["mouse"]]
    assert [tab["color"] for tab in loaded["tabs"]] == [0, 1] and "excluded_terms" not in loaded and "weekly_number" not in loaded


def test_skipping_hides_without_teaching(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, view = app.test_client(), lambda: feed(conn, settings, settings["tabs"][0]["id"], 14)["papers"]
    with db.connect() as conn:
        paper_id = view()[0]["id"]
        examples = conn.execute("SELECT count(*) FROM ratings").fetchone()[0]
    client.post("/skip", json={"paper": paper_id, "tab": settings["tabs"][0]["id"], "skipped": True})
    with db.connect() as conn:
        assert paper_id not in {p["id"] for p in view()}
        assert conn.execute("SELECT count(*) FROM ratings").fetchone()[0] == examples and db.get_meta(conn, "stale") == "0"
    client.post("/skip", json={"paper": paper_id, "tab": settings["tabs"][0]["id"], "skipped": False})
    with db.connect() as conn:
        assert paper_id in {p["id"] for p in view()}


def test_update_restarts_with_new_settings(services, settings, monkeypatch):
    import threading
    from paperfeed import web
    seen, reached, release = [], threading.Event(), threading.Event()

    def slow_update(progress):
        seen.append(len(settings_file.load()["categories"]))
        if len(seen) == 1:
            reached.set()
            release.wait(5)
        progress("working")

    monkeypatch.setattr(ingest, "run_update", slow_update)
    client = app.test_client()
    client.post("/update", json={})
    assert reached.wait(5)
    settings["categories"] = ["ecology"]
    settings_file.save(settings)
    client.post("/update", json={})
    release.set()
    for _ in range(100):
        if not web.job["running"]:
            break
        threading.Event().wait(0.02)
    assert seen == [2, 1] and not web.job["running"] and not web.job["failed"]


def test_tabs_can_be_reordered_and_saved(services, settings):
    client = app.test_client()
    first, second = [tab["id"] for tab in settings["tabs"]]
    color = settings_file.load()["tabs"][1]["color"]
    client.post("/tabs/order", json={"tabs": [second, first]})
    assert [(t["id"], t["color"]) for t in settings_file.load()["tabs"]][0] == (second, color)
    client.post("/settings", data={"tab_id": [second, ""], "tab_name": ["Renamed", "New"], "tab_description": ["x", "y"],
                                   "tab_required": ["", "a\nb"], "tab_excluded": ["c", ""], "tab_cutoff": ["", "80"], "tab_authors": ["", ""], "tab_color": ["", ""], "category": ["ecology"]})
    saved = settings_file.load()["tabs"]
    assert saved[0]["id"] == second and saved[0]["name"] == "Renamed" and saved[0]["excluded_terms"] == ["c"]
    assert saved[1]["required_terms"] == ["a", "b"] and saved[1]["color"] != saved[0]["color"]


def test_preprint_and_journal_version_shown_once(services, settings):
    preprint = services.paper("centriole", preprint=True, category="cell biology")
    journal = services.paper("centriole", in_pubmed=True)
    services.links = [(preprint["doi"], journal["doi"])]
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    with db.connect() as conn:
        shown = {p["doi"]: p for p in feed(conn, settings, settings["tabs"][0]["id"], 14)["papers"]}
        assert preprint["doi"] not in shown and shown[journal["doi"]]["preprint_date"]
        set_rating(conn, paper_row(preprint["doi"])["id"], settings["tabs"][0]["id"], 1, "rating")
        assert journal["doi"] not in {p["doi"] for p in feed(conn, settings, settings["tabs"][0]["id"], 14)["papers"]}


# ---------- ranking ----------

def test_ranking_learns_each_tab(services, settings):
    teach(services, settings, "centriole", 0)
    teach(services, settings, "imaging", 1)
    ingest.run_update()
    topic = {p["doi"]: p["topic"] for p in services.papers}
    with db.connect() as conn:
        for tab, expected in zip(settings["tabs"], ("centriole", "imaging")):
            papers = feed(conn, settings, tab["id"], 14)["papers"]
            relevant = sum(topic[p["doi"]] == expected and bool(p["abstract"]) for p in papers)
            top = papers[:relevant]
            assert sum(topic[p["doi"]] == expected for p in top) / relevant > 0.85


def test_negative_ratings_lower_similar_papers(services, settings):
    teach(services, settings, "centriole", 0)
    teach(services, settings, "ecology", 0)
    ingest.run_update()
    tab = settings["tabs"][0]["id"]
    topic = {p["doi"]: p["topic"] for p in services.papers}

    def mean_ecology_rank():
        with db.connect() as conn:
            papers = feed(conn, settings, tab, 14)["papers"]
        places = [i for i, p in enumerate(papers) if topic[p["doi"]] == "ecology"]
        return sum(places) / len(places) / len(papers)

    before = mean_ecology_rank()
    with db.connect() as conn:
        papers = [p for p in feed(conn, settings, tab, 14)["papers"] if topic[p["doi"]] == "ecology"]
        for p in papers[:6]:
            set_rating(conn, p["id"], tab, -1, "rating")
    ranking.rank_if_stale()
    assert mean_ecology_rank() > before


def test_description_alone_ranks(services, settings):
    settings["tabs"][0]["description"] = "Centriole duplication, PLK4 and centrosome assembly at the spindle"
    settings_file.save(settings)
    ingest.run_update()
    topic = {p["doi"]: p["topic"] for p in services.papers}
    with db.connect() as conn:
        papers = feed(conn, settings, settings["tabs"][0]["id"], 14)["papers"]
    assert all(topic[p["doi"]] == "centriole" for p in papers[:5])


# ---------- seek ----------

def test_missed_paper_causes(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    check = lambda doi: seek.diagnose(doi, settings_file.load())
    assert check(services.paper("neural", in_pubmed=True)["doi"])["cause"] == "ranking"
    unfollowed = services.paper("centriole", preprint=True, category="ecology")
    result = check(f"https://www.biorxiv.org/content/{unfollowed['doi']}v1")
    assert result["cause"] == "category" and result["ranks"][0]["score"] > 50
    old = [p for p in services.papers if not p["preprint"] and p["in_pubmed"]][-1]
    assert check(old["doi"])["cause"] == "before"
    services.paper("immunity", in_pubmed=True)
    elsewhere = {**services.paper("immunity", in_pubmed=True), "doi": "10.5555/elsewhere", "journal": "Other Journal",
                 "issns": ["1111-1119"], "pmid": "49999999", "title": "Something published elsewhere entirely"}
    services.papers.append(elsewhere)
    result = check("49999999")
    assert result["cause"] == "journal" and result["fixes"][0]["value"] == "journal"
    hidden = {**elsewhere, "doi": "10.5555/hidden", "issns": ["2050-084X"], "journal": "eLife", "pmid": "49999998",
              "title": "A record that the update did not receive", "day": date.today() - timedelta(days=5)}
    services.papers.append(hidden)
    assert check(hidden["doi"])["cause"] == "gap"
    assert "error" in check("10.5555/nothing") and "error" in check("hello")
    for tab in settings["tabs"]:
        tab["excluded_terms"] = ["dopamine"]
    settings_file.save(settings)
    dropped = next(row["doi"] for row in rows("SELECT doi, abstract FROM papers WHERE status='feed'") if "dopamine" in row["abstract"])
    assert check(dropped)["cause"] == "filter"


def test_missed_paper_fix_through_the_page(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    paper = services.paper("centriole", preprint=True, category="ecology")
    client = app.test_client()
    assert b"which you do not follow" in client.post("/seek", data={"reference": paper["doi"]}).data
    client.post("/seek/apply", data={"paper": paper_row(paper["doi"])["id"], "fix": "category"})
    assert "ecology" in settings_file.load()["categories"]


# ---------- pages ----------

def test_pages_and_safety(services, settings):
    client = app.test_client()
    for path in ("/saved", "/ratings", "/seek", "/settings", "/status"):
        assert client.get(path).status_code == 200
    teach(services, settings, "centriole", 0)
    assert b"rerank due" in get_page(client, "/").data
    ingest.run_update()
    assert b"rerank due" not in get_page(client, "/").data
    page = get_page(client, "/")
    assert b"below cutoff" in page.data
    assert client.get(f"/tab/{settings['tabs'][0]['id']}?days=30").status_code == 200
    paper_id = rows("SELECT id FROM papers WHERE status='feed'")[0]["id"]
    body = {"paper": paper_id, "tab": "*", "rating": -1}
    assert client.post("/rate", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403
    assert client.post("/rate", json=body).status_code == 200
    assert len(rows("SELECT * FROM ratings WHERE paper_id=?", paper_id)) == 2


def test_zotero_export(services, settings):
    import io, json
    content = json.dumps([{"type": "article-journal", "title": "A paper from my library about centriole assembly",
                           "DOI": "10.5555/z1", "author": [{"family": "Example", "given": "A"}],
                           "issued": {"date-parts": [[2024, 5]]}}, {"type": "book", "title": "A book"}])
    client = app.test_client()
    client.post("/ratings/file", data={"file": (io.BytesIO(content.encode()), "library.json")})
    queued = rows("SELECT p.* FROM import_queue q JOIN papers p ON p.id=q.paper_id")
    assert [row["doi"] for row in queued] == ["10.5555/z1"] and queued[0]["status"] == "imported"
    client.post("/ratings/assign", json={"paper": queued[0]["id"], "tabs": [settings["tabs"][0]["id"]]})
    assert rows("SELECT * FROM ratings") and not rows("SELECT * FROM import_queue")


def test_text_model_vectors_are_cached(services, settings, monkeypatch):
    """Uses a stand-in with the sentence-transformers interface, so no download is needed."""
    import numpy as np
    from sklearn.feature_extraction.text import HashingVectorizer
    from paperfeed import embed

    class Model:
        encoded = 0

        def encode(self, texts, normalize_embeddings, show_progress_bar):
            Model.encoded += len(texts)
            return HashingVectorizer(n_features=256).transform(texts).toarray().astype(np.float64)

    monkeypatch.setitem(embed.loaded, "stand-in", Model())
    settings["model"] = "stand-in"
    settings_file.save(settings)
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    first = Model.encoded
    topic = {p["doi"]: p["topic"] for p in services.papers}
    with db.connect() as conn:
        db.mark_stale(conn)
        papers = feed(conn, settings, settings["tabs"][0]["id"], 14)["papers"]
    assert sum(topic[p["doi"]] == "centriole" for p in papers[:8]) >= 7
    ranking.rank_if_stale()
    assert first > 0 and Model.encoded == first


def test_ratings_can_be_edited(services, settings):
    teach(services, settings, "centriole", 0, count=1)
    with db.connect() as conn:
        conn.execute("UPDATE ratings SET added='2024-01-01'")
    paper_id, (first, second) = rows("SELECT paper_id FROM ratings")[0][0], [tab["id"] for tab in settings["tabs"]]
    client = app.test_client()
    assert b"rating-list" in client.get("/ratings").data
    client.post("/rate", json={"paper": paper_id, "tab": second, "rating": -1})
    client.post("/rate", json={"paper": paper_id, "tab": first, "rating": 0})
    assert [tuple(r) for r in rows("SELECT tab_id, rating, added FROM ratings")] == [(second, -1, "2024-01-01")]
    client.post("/rate", json={"paper": paper_id, "tab": "*", "rating": 0})
    assert not rows("SELECT * FROM ratings")


def test_picks_side_lists_rated_and_imported_papers(services, settings):
    teach(services, settings, "centriole", 0, count=2)
    ingest.run_update()
    first, second = [tab["id"] for tab in settings["tabs"]]
    with db.connect() as conn:
        new = feed(conn, settings, first, 14)["papers"][0]
        set_rating(conn, new["id"], first, 1, "rating")
        assert new["id"] in [p["id"] for p in ranking.list_rated(conn, first, 1)]
        assert len(ranking.list_rated(conn, first, 1)) == 3
        assert ranking.list_rated(conn, second, 1) == []
        assert new["id"] not in {p["id"] for p in feed(conn, settings, first, 14)["papers"]}
    assert new["title"].split(" (")[0].encode() in app.test_client().get(f"/tab/{first}").data


@pytest.mark.parametrize("given, expected", [
    ("2023-05-09", "2023-05-09"), ("2023-05-09T10:00:00Z", "2023-05-09"), ("2023-05-00", "2023-05"), ("2023", "2023"),
    ("2023/5/9", "2023-05-09"), ("March 2021", "2021-03"), ("12 Nov 2020", "2020-11"), ("05/2023", "2023-05"),
    ("04/05/2023", "2023"), ("November 2", ""), ("", ""), (None, "")])
def test_clean_date(given, expected):
    assert text.clean_date(given) == expected


def test_picks_are_listed_latest_first(services, settings):
    tab, other = [tab["id"] for tab in settings["tabs"]]
    ids = {}
    with db.connect() as conn:
        for title, published in [("b", "March 2021"), ("d", ""), ("a", "2026-12-01"), ("c", "2019")]:
            paper_id, _ = ingest.store(conn, text.record(title=title, published=published, source="import"))
            ids[title] = paper_id
            set_rating(conn, paper_id, tab, 1, "import", "2020-01-01" if title == "c" else None)      # as if long in Zotero
        titles = lambda tab_id: [p["title"] for p in ranking.list_rated(conn, tab_id, 1)]
        assert titles(tab) == ["c", "a", "d", "b"]
        set_rating(conn, ids["d"], other, 1, "rating")
        set_rating(conn, ids["b"], other, 1, "rating")
        assert titles(tab) == ["c", "a", "d", "b"] and titles(other) == ["b", "d"]
    page = app.test_client().get("/ratings").data.decode()
    listed = re.findall(r'data-paper="(\d+)" data-ratings', page)
    assert listed == [str(ids[title]) for title in "bdca"]


def test_rerank_applies_settings_without_fetching(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]
    tab["excluded_terms"] = ["centriole"]
    settings_file.save(settings)
    calls = len(services.calls)
    has_term = lambda: sum("centriole" in rows("SELECT abstract FROM papers WHERE id=?", paper_id)[0]["abstract"]
                           for paper_id, tab_id in scores() if tab_id == tab["id"])
    get_page(client, "/")
    assert has_term() > 0           # opening the feed does not re-rank by itself
    assert client.post("/rerank").status_code == 200
    assert has_term() == 0 and not [url for url in services.calls[calls:] if "openalex" not in url]


@pytest.mark.parametrize("authors, shown", [([], ""), (["A One"], "A One"), (["A One", "B Two"], "A One, B Two"),
                                            (["A One", "B Two", "C Three"], "A One, …, C Three")])
def test_author_names(authors, shown):
    from paperfeed.web import show_names
    assert show_names(authors) == show_names(json.dumps(authors)) == shown


def test_badges_count_what_each_tab_shows(services, settings):
    teach(services, settings, "centriole", 0)
    teach(services, settings, "imaging", 1)
    ingest.run_update()
    client, ids = app.test_client(), [tab["id"] for tab in settings["tabs"]]
    before = client.get("/counts?days=14").json
    with db.connect() as conn:
        assert before == {i: feed(conn, settings, i, 14)["above"] for i in ids} and before[ids[0]]
        top = feed(conn, settings, ids[0], 14)["papers"][0]["id"]
    client.post("/rate", json={"paper": top, "tab": ids[0], "rating": 1})
    assert client.get("/counts?days=14").json == {ids[0]: before[ids[0]] - 1, ids[1]: before[ids[1]]}
    assert client.get("/").location == f"/tab/{ids[0]}" and client.get("/tab/gone").status_code == 302


# ---------- citations ----------

def in_window(services, topic, **match):
    return [p for p in services.papers if p["topic"] == topic and p["day"] >= date.today() - timedelta(days=10)
            and (not p["preprint"] or p["category"] in ("cell biology", "bioinformatics")) and p["in_pubmed"]]


def score_of(doi, tab):
    return scores()[paper_row(doi)["id"], tab]


def test_references_count_and_a_paper_without_them_does_not_lose_out(services, settings):
    teach(services, settings, "centriole", 0)
    tab, picks = settings["tabs"][0]["id"], rows("SELECT doi FROM papers")
    by_doi = {p["doi"]: p for p in services.papers}
    core = [f"W9{n}" for n in range(12)]
    for row in picks:
        by_doi[row["doi"]]["refs"] = core[:8] + by_doi[row["doi"]]["refs"][:8]
    linked, unlinked, unknown = in_window(services, "neural")[:3]
    unknown["refs"] = []
    services.down.add("api.openalex.org")
    ingest.run_update()
    before = {p["doi"]: score_of(p["doi"], tab) for p in (linked, unlinked, unknown)}
    assert rows("SELECT * FROM fetches WHERE source='openalex' AND error != ''")       # reported, and the update went on
    services.down.clear()
    linked["refs"] = core[:8] + linked["refs"][:8]
    ingest.run_update()
    after = {doi: score_of(doi, tab) - score for doi, score in before.items()}
    assert after[linked["doi"]] > 10 + after[unlinked["doi"]] and after[unknown["doi"]] > after[unlinked["doi"]] - 5
    with db.connect() as conn:
        paper_id = paper_row(linked["doi"])["id"]
        assert ranking.shared_references(conn, [paper_id], tab) == {paper_id: 8}
        at = ranking.ready["position"][paper_row(unknown["doi"])["id"]]
    reasons = ranking.outcomes[tab][1]["reasons"]
    assert reasons[at, ranking.REASONS.index("references")] == 0 and reasons[ranking.ready["position"][paper_id], ranking.REASONS.index("references")] > 0


def test_reference_lists_are_asked_for_again_later(services, settings):
    paper = services.paper("centriole", in_pubmed=True)
    refs, paper["refs"] = paper["refs"], []
    ingest.run_update()
    paper_id = paper_row(paper["doi"])["id"]
    paper["refs"] = refs
    ingest.run_update()
    assert not rows("SELECT * FROM citations WHERE paper_id=?", paper_id)       # asked today already
    with db.connect() as conn:
        conn.execute("UPDATE checked SET at=?", (str(date.today() - timedelta(days=6)),))
    ingest.run_update()
    assert len(db.unpack_works(rows("SELECT * FROM citations WHERE paper_id=?", paper_id)[0]["works"])) == len(set(refs)) + 1


def test_rated_papers_without_abstract_are_completed(services, settings):
    paper = services.paper("centriole", in_pubmed=True)
    with db.connect() as conn:
        paper_id, _ = ingest.store(conn, text.record(doi=paper["doi"], title=paper["title"], source="import"))
        set_rating(conn, paper_id, settings["tabs"][0]["id"], 1, "import")
    app.test_client().post("/rerank")
    row = paper_row(paper["doi"])
    assert row["abstract"] and row["status"] == "imported"
    assert rows("SELECT * FROM citations WHERE paper_id=?", paper_id)


def test_own_picks_are_scored_as_if_unseen(services, settings):
    """A pick that does not belong should not get a high score just for being a pick."""
    teach(services, settings, "centriole", 0)
    odd = services.paper("ecology", in_pubmed=True)
    with db.connect() as conn:
        paper_id, _ = ingest.store(conn, text.record(doi=odd["doi"], title=odd["title"], abstract=odd["abstract"], source="import"))
        set_rating(conn, paper_id, settings["tabs"][0]["id"], 1, "import")
    ingest.run_update()
    assert score_of(odd["doi"], settings["tabs"][0]["id"]) < 40


# ---------- checking and importing ----------

def test_seek_page_scores_any_paper(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    good = services.paper("centriole", preprint=True, category="ecology")
    result = seek.diagnose(good["doi"], settings)
    assert result["ranks"][0]["score"] >= 50 and result["ranks"][0]["rating"] == 0 and result["ranks"][0]["closest"]
    assert seek.diagnose(services.paper("neural", preprint=True, category="ecology")["doi"], settings)["ranks"][0]["score"] < 50
    page = app.test_client().post("/seek", data={"reference": good["doi"]}).data.decode()
    assert 'data-rating="1"' in page and "--score: " in page


def test_import_reports_what_failed(services, settings, monkeypatch):
    import io, json
    client = app.test_client()
    good = services.paper("centriole", in_pubmed=True)["doi"]
    client.post("/ratings/dois", data={"dois": f"{good}\nnot a doi\n10.5555/unknown\n{good}"})
    page = client.get("/ratings").data.decode()
    assert "1 ready to assign." in page and "2 failed to import." in page
    assert "no DOI or PubMed ID in it" in page and "not found in PubMed" in page
    export = [{"type": "article-journal", "title": "Fine"}, {"type": "book", "title": "A book"},
              {"type": "article-journal", "title": "Broken", "issued": "2020"}, {"type": "article-journal", "DOI": "10.5555/x"}]
    client.post("/ratings/file", data={"file": (io.BytesIO(json.dumps(export).encode()), "library.json")})
    page = client.get("/ratings").data.decode()
    assert "1 ready to assign." in page and "3 failed to import." in page and "A book" in page and "Broken" in page
    client.post("/ratings/file", data={"file": (io.BytesIO(b"nonsense"), "bad.json")})
    assert "1 failed to import." in client.get("/ratings").data.decode()
    page = client.get("/ratings").data.decode()
    assert 'id="report"' not in page and "Last import" in page and "1 failed to import." in page     # announced once, then kept


def test_zotero_items_report_failures(monkeypatch):
    from paperfeed.sources import zotero
    entries = [
        {"data": {"itemType": "journalArticle", "title": "Good", "extra": "DOI: 10.5555/extra", "dateAdded": "2024-01-02T03:04:05Z"}},
        {"data": {"itemType": "attachment", "title": "loose.pdf"}}, {"data": {"itemType": "note"}},
        {"data": {"itemType": "bookSection", "title": "Chapter"}}, {"data": {"itemType": "journalArticle", "title": "Odd", "creators": [None]}}]
    monkeypatch.setattr(zotero, "get", lambda path: entries)
    found, failed = zotero.items("KEY")
    assert [(paper["doi"], added) for paper, added in found] == [("10.5555/extra", "2024-01-02")]
    assert failed == [("loose.pdf", "a file with no paper details in Zotero"), ("Chapter", "a book section, not a paper"),
                      ("Odd", "could not be read (AttributeError)")]


def test_text_vectors_are_adjusted_against_the_pool():
    import numpy as np
    rng = np.random.default_rng(0)
    rows_ = rng.normal(size=(300, 32)) + 5 * np.eye(32)[0]
    rows_ /= np.linalg.norm(rows_, axis=1, keepdims=True)
    adjusted, apply = features.adjust(rows_, list(range(300)))
    assert np.allclose(np.linalg.norm(adjusted, axis=1), 1) and np.allclose(apply(rows_[:2]), adjusted[:2])
    assert abs((adjusted @ adjusted.T).mean()) < 0.02 < (rows_ @ rows_.T).mean()


def test_period_is_remembered(services, settings):
    client, path = app.test_client(), f"/tab/{settings['tabs'][0]['id']}"
    selected = lambda url: client.get(url).data.decode().split(" selected>")[0].rsplit('value="', 1)[1].rstrip('" ')
    assert selected(path) == "7"
    assert selected(path + "?days=30") == "30"
    client.get("/ratings")
    assert selected(path) == "30" and selected(path + "?days=999") == "30"


def test_papers_already_added_can_be_sorted_again(services, settings):
    client, (first, second) = app.test_client(), [tab["id"] for tab in settings["tabs"]]
    doi = services.paper("centriole", in_pubmed=True)["doi"]
    with db.connect() as conn:
        paper_id, _ = ingest.store(conn, text.record(doi=doi, title="A paper added long ago", source="import"))
        set_rating(conn, paper_id, first, 1, "import", "2024-01-01")
    record = text.record(doi=doi, title="A paper added long ago", source="import")
    labels = lambda: {row["tab_id"]: (row["rating"], row["added"]) for row in rows("SELECT * FROM ratings")}
    from paperfeed.web import finish_import, queue_papers

    # A collection only offers it; asking by DOI brings it straight up.
    with app.test_request_context():
        finish_import([queue_papers([(record, "")], "Thesis")])
    assert not rows("SELECT * FROM import_queue") and b"Assign that one again" in client.get("/ratings").data
    client.post("/ratings/report/again")
    assert rows("SELECT * FROM import_queue") and b"Already added" in client.get("/ratings").data
    client.post("/ratings/assign", json={"paper": paper_id, "tabs": [first]})
    client.post("/ratings/dois", data={"dois": doi})
    assert rows("SELECT * FROM import_queue")

    before = client.post("/ratings/assign", json={"paper": paper_id, "tabs": [second]}).json["ratings"]
    assert labels() == {second: (1, "2024-01-01")}          # moved, and still counts as an old pick
    client.post("/ratings/assign", json={"paper": paper_id, "tabs": [], "undo": {"collection": "x", "added": "", "ratings": before}})
    assert labels() == {first: (1, "2024-01-01")} and rows("SELECT * FROM import_queue")


def test_seek_by_title_searches_the_archive(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    titles = {"a": "Energy coupling in the transporter NorA", "b": "NorA is inhibited by miniproteins"}
    with db.connect() as conn:
        ids = {key: ingest.store(conn, text.record(title=title, source="import"))[0] for key, title in titles.items()}
    calls = len(services.calls)
    find = lambda words, **more: seek.diagnose(words, settings, **more)
    assert {row["id"] for row in find("nora")["found"]} == set(ids.values())
    assert find("NorA energy")["paper_id"] == ids["a"]                                  # one match opens directly
    assert find("Energy copling in the transporter NorA.")["paper_id"] == ids["a"]      # tolerates a typo in a long title
    assert find("", paper_id=ids["b"])["paper_id"] == ids["b"]
    assert "Nothing in your archive" in find("zebra")["error"] and "error" in find("100%") and "link" in find("https://example.org/paper")["error"]
    assert len(services.calls) == calls                                                 # nothing was looked up online
    page = app.test_client().post("/seek", data={"reference": "nora"}).data.decode().replace("<mark>", "").replace("</mark>", "")
    assert all(title in page for title in titles.values()) and 'name="paper"' in page
    assert 'class="tab-scores"' in app.test_client().post("/seek", data={"reference": "nora", "paper": ids["a"]}).data.decode()


def test_doi_import_uses_the_archive_first(services, settings):
    ingest.run_update()
    known = services.paper("centriole", in_pubmed=True)
    calls = len(services.calls)
    app.test_client().post("/ratings/dois", data={"dois": f"{known['doi']}\n{known['pmid']}"})
    assert len(services.calls) == calls and len(rows("SELECT * FROM import_queue")) == 1
    assert "1 ready to assign." in app.test_client().get("/ratings").data.decode()


def test_source_status_is_in_settings(services, settings):
    services.down.add("eutils.ncbi.nlm.nih.gov")
    ingest.run_update()
    page = app.test_client().get("/settings").data.decode()
    assert "Refetch recent" in page and "HTTP 503" in page and "/settings#sources" in page


def test_bulk_sorting_says_what_was_new(services, settings):
    client, tab = app.test_client(), settings["tabs"][0]
    with db.connect() as conn:
        for n in range(5):
            paper_id, _ = ingest.store(conn, text.record(title=f"Paper number {n}", source="import"))
            conn.execute("INSERT INTO import_queue VALUES (?, 'Mixed', '')", (paper_id,))
            if n < 2:
                set_rating(conn, paper_id, tab["id"], 1, "import", "2024-01-01")
    def assign(tab_id):
        return client.post("/ratings/assign-all", data={"collection": "Mixed", "tab": tab_id}, follow_redirects=True).data.decode()
    assert "3 new in Project. 2 were already there." in assign(tab["id"])
    assert len(rows("SELECT * FROM ratings WHERE added='2024-01-01'")) == 2
    client.post("/ratings/dois", data={"dois": services.paper("centriole", in_pubmed=True)["doi"]})
    assert "1 discarded." in client.post("/ratings/assign-all", data={"collection": "Pasted papers", "tab": ""}, follow_redirects=True).data.decode()


def test_seek_messages_say_what_changed(services, settings):
    client, tab = app.test_client(), settings["tabs"][0]
    settings["tabs"][0]["excluded_terms"] = ["mouse"]
    settings_file.save(settings)
    with db.connect() as conn:
        paper_id, _ = ingest.store(conn, text.record(title="A long paper title", journal="Nature Methods X", issns=["1111-1119"], source="import"))

    def apply(**form):
        page = client.post("/seek/apply", data={"paper": paper_id, **form}, follow_redirects=True).data.decode()
        return page.split('class="toast">')[1].split("</div>")[0]

    message = apply(fix="journal")
    assert message.startswith("Nature Methods X added to sources.") and 'class="update"' in message and "title" not in message
    assert apply(fix=f"excluded|{tab['id']}|mouse").startswith("&#34;mouse&#34; is no longer excluded from Project.")
    assert apply(fix="unskip").startswith("Back in the feed.") and apply().startswith("Nothing was selected.")


def test_a_tab_can_collect_a_paper_type():
    """Picks on different subjects that all offer a new method: other methods should come before other papers on those subjects."""
    import numpy as np
    subjects = ["yeast", "maize", "zebrafish", "archaea", "bacteria", "fungi", "lizards", "viruses", "cattle", "spiders"]
    method = [f"Here we present a scalable open-source platform for {name}. It is freely available software for work on {name}." for name in subjects]
    finding = [f"The growth of {name} depends on temperature. We found that {name} respond to {word}." for name in subjects for word in ("light", "salt", "stress")]
    texts, rng = method + finding, np.random.default_rng(0)
    subject = {name: rng.normal(size=30) for name in subjects}
    offers = rng.normal(size=30) * 0.35                                       # a faint trace of the type, as in a real text model
    vectors = features.unit(np.array([subject[next(name for name in subjects if name in text)] + offers * (i < len(method)) + rng.normal(size=30) * 0.2
                                      for i, text in enumerate(texts)]))
    paper_type, judge = features.paper_types(vectors, texts)
    assert np.allclose(judge(vectors[:3], texts[:3]), paper_type[:3], atol=1e-5)
    def found(parts):
        score = ranking.score_tab(parts, len(texts), np.arange(len(texts)), np.arange(5), np.ones(5), np.array([], dtype=int))[0].sum(axis=1)
        return set(np.argsort(-score)[:10]) >= set(range(10))
    assert found({"meaning": vectors, "paper_type": paper_type}) and not found({"meaning": vectors})


def test_a_paper_outside_the_feed_is_judged_like_those_in_it():
    """What score_tab returns for other papers agrees with the scores of papers it was made with, and rejects push down."""
    import numpy as np
    rng = np.random.default_rng(0)
    vectors = features.unit(rng.normal(size=(300, 20)) + 2 * np.eye(20)[np.repeat([0, 1, 2], [20, 20, 260])])
    parts = {"meaning": vectors, "references": np.where(np.arange(300)[:, None] % 3 == 0, 0, vectors[:, :8]).astype(np.float32)}
    parts["references"] = features.unit(parts["references"])
    run = lambda rejects: ranking.score_tab(parts, 300, rng.permutation(300), np.arange(8), np.ones(8), np.array(rejects, dtype=int))
    points, judge = run([])
    others = np.arange(8, 300)
    assert np.allclose(judge({name: part[others] for name, part in parts.items()}), points[others], atol=1e-3)
    assert run(range(20, 30))[0].sum(axis=1)[30:40].mean() < points.sum(axis=1)[30:40].mean()


def test_text_model_vectors_and_descriptions_rank_together(services, settings, monkeypatch):
    """The path used with the text model installed, with a stand-in model."""
    import zlib
    import numpy as np
    from paperfeed import embed, settings as settings_file

    class Model:
        def encode(self, texts, **options):
            vectors = np.array([sum(np.random.default_rng(zlib.crc32(word.encode())).normal(size=48)
                                    for word in text.lower().split() or ["empty"]) for text in texts])
            return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    saved = settings_file.load()
    saved["tabs"][0]["description"], saved["tabs"][1]["description"] = "centriole assembly", "protein folding"
    monkeypatch.setitem(embed.loaded, "stand-in", Model())
    monkeypatch.setattr(ranking.settings_file, "load", lambda: {**saved, "model": "stand-in"})
    ingest.run_update()
    with db.connect() as conn:
        db.mark_stale(conn)
    ranking.rank_if_stale()
    scored = scores()
    assert len({tab_id for _, tab_id in scored}) == 2 and all(np.isfinite(score) for score in scored.values())
    assert rows("SELECT * FROM vectors") and rows("SELECT value FROM meta WHERE key='method'")[0]["value"] == "stand-in"


# ---------- a tab you have finished stays finished ----------

def shown_ids(client, tab_id, days=14):
    """What a tab displays without opening the collapsed list: (above the cutoff, wildcards)."""
    with db.connect() as conn:
        view = ranking.tab_view(ranking.feed_papers(conn, settings_file.load(), days), settings_file.load(), tab_id)
    return [p["id"] for p in view["papers"][:view["shown"]]], [p["id"] for p in view["wildcards"]]


def test_sorting_brings_in_the_next_paper(services, settings, monkeypatch):
    monkeypatch.setattr(ranking, "SHOW_AT_MOST", 3)
    settings_file.save({**settings, "cutoff": 1})
    teach(services, settings_file.load(), "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    first, seen = shown_ids(client, tab)[0], set()
    for label in (1, -1, None, 1):
        now = shown_ids(client, tab)[0]
        assert len(now) == 3 and not seen & set(now)                    # rated papers leave, and others take their place
        if label:
            client.post("/rate", json={"paper": now[0], "tab": tab, "rating": label})
        else:
            client.post("/skip", json={"paper": now[0], "tab": tab, "skipped": True})
        seen.add(now[0])
        page = client.get(f"/tab/{tab}?days=14").text                   # showing the tab is what applies a rating
        assert f'data-paper="{now[0]}"' not in page.split('id="side"')[0]
    assert set(shown_ids(client, tab)[0]) - set(first)


def test_a_rating_counts_at_once_and_exactly(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    before, seen = scores(), shown_ids(client, tab)[0]
    client.post("/rate", json={"paper": seen[0], "tab": tab, "rating": -1})
    assert not client.get("/status").json["stale"]                      # nothing left to do for Re-rank
    client.get(f"/tab/{tab}?days=14")
    with db.connect() as conn:
        live = ranking.current_scores(conn)[tab]
    assert scores() == before                                           # not stored: the rating is enough
    placed = lambda ranked: {i: ranking.display_score(score) for i, score in zip(ranked["ids"].tolist(), ranked["scores"].tolist())}
    was = {i: score for (i, tab_id), score in before.items() if tab_id == tab}
    changed = [i for i, score in placed(live).items() if score != ranking.display_score(was[i])]
    exact = dict(zip(live["ids"].tolist(), live["scores"].tolist()))
    # An unchanged number means an unchanged place. Around 0, only the sign may differ.
    assert changed and all(exact[i] == was[i] or min(exact[i], was[i]) <= 0 for i in was if i not in changed)
    cutoff = settings_file.cutoff(settings, tab)
    assert all(placed(live)[i] >= cutoff for i in shown_ids(client, tab)[0])
    client.post("/rerank")                                              # a full ranking agrees
    with db.connect() as conn:
        assert placed(ranking.read_scores(conn)[tab]) == placed(live) == placed(ranking.current_scores(conn)[tab])


def test_a_rating_made_before_a_restart_still_counts(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    client.post("/rate", json={"paper": shown_ids(client, tab)[0][0], "tab": tab, "rating": -1})
    client.get(f"/tab/{tab}?days=14")
    before = shown_ids(client, tab)
    for kept in (ranking.ready, ranking.outcomes, ranking.live, ranking.applied, ranking.remembered):
        kept.clear()
    ranking.state["of"] = None
    client.get(f"/tab/{tab}?days=14")                                   # not prepared yet: the last full ranking
    ranking.warm()
    client.get(f"/tab/{tab}?days=14")
    assert shown_ids(client, tab) == before


def test_rating_a_wildcard_leaves_the_others(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    above, wild = shown_ids(client, tab)
    assert len(wild) == 2
    client.post("/skip", json={"paper": wild[0], "tab": tab, "skipped": True})
    now = shown_ids(client, tab)[1]
    assert wild[1] in now and wild[0] not in now


def test_seeking_a_paper_leaves_the_feed_alone(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    for paper_id in shown_ids(client, tab)[0]:
        client.post("/rate", json={"paper": paper_id, "tab": tab, "rating": -1})
    client.get(f"/tab/{tab}?days=14")
    before, seen = scores(), shown_ids(client, tab)
    for doi in (services.paper("centriole", preprint=True, category="ecology")["doi"], services.paper("neural", in_pubmed=True)["doi"]):
        assert seek.diagnose(doi, settings)["ranks"][0]["score"] is not None
    assert scores() == before and shown_ids(client, tab) == seen


def test_a_second_record_of_a_sorted_paper_stays_hidden(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    paper_id = shown_ids(client, tab)[0][0]
    client.post("/rate", json={"paper": paper_id, "tab": tab, "rating": 1})
    paper = dict(rows("SELECT * FROM papers WHERE id=?", paper_id)[0])
    with db.connect() as conn:      # for example a revised version listed under its own DOI
        again, is_new = ingest.store(conn, text.record(doi="10.5555/version.2", title=paper["title"], abstract=paper["abstract"],
                                                       journal="eLife", issns=["2050-084X"], source="crossref"))
        ingest.recheck(conn, settings, [again])
    ranking.rank_if_stale()
    assert is_new and again not in {p for part in shown_ids(client, tab) for p in part}


def test_nothing_moves_when_the_day_changes(services, settings, monkeypatch):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    before = shown_ids(client, tab, 7)

    class Tomorrow(date):
        @classmethod
        def today(cls):
            return date.fromordinal(date.today().toordinal() + 1)

    monkeypatch.setattr(ranking, "date", Tomorrow)
    assert shown_ids(client, tab, 7) == before


def test_pages_are_never_shown_from_the_browser_cache(services, settings):
    assert app.test_client().get("/saved").headers["Cache-Control"] == "no-store"


# ---------- settings and picks ----------

def test_cutoff_can_be_changed(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    form = {"tab_id": [t["id"] for t in settings["tabs"]], "tab_name": ["Project", "Methods"], "tab_description": ["", ""],
            "tab_required": ["", ""], "tab_excluded": ["", ""], "tab_cutoff": ["", ""], "tab_authors": ["", ""], "tab_color": ["", ""], "category": settings["categories"]}
    shown = {}
    for cutoff in (20, 50, 74):
        client.post("/settings", data={**form, "cutoff": cutoff})
        shown[cutoff] = set(shown_ids(client, tab)[0])
    assert settings_file.load()["cutoff"] == 74 and shown[74] < shown[50] <= shown[20]
    client.post("/settings", data=form)
    assert settings_file.load()["cutoff"] == 74         # not in the form, so kept
    assert 'style="--cutoff: 74%"' in client.get("/settings").data.decode()
    client.post("/settings", data={**form, "cutoff": 20, "tab_cutoff": ["74", ""]})         # one tab stricter than the rest
    assert set(shown_ids(client, tab)[0]) == shown[74]
    changed = settings_file.load()
    assert [settings_file.cutoff(changed, each["id"]) for each in changed["tabs"]] == [74, 20]
    assert [each["cutoff"] for each in client.get("/map/data").json["tabs"]] == [74, 20]


def test_starter_button_leaves_after_setup(services, settings):
    client = app.test_client()
    button = lambda: 'id="starter"' in client.get("/settings").data.decode()
    assert button()
    client.post("/journals", json={"starter": True})
    assert not button()
    settings_file.save(settings)
    assert button()
    ingest.run_update()
    assert not button()


def test_picks_can_be_saved(services, settings):
    teach(services, settings, "centriole", 0, count=1)
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    paper_id = rows("SELECT paper_id FROM ratings")[0][0]
    for path in ("/ratings", f"/tab/{tab}"):
        assert 'class="round save" aria-pressed="false"' in client.get(path).data.decode()
    client.post("/save", json={"paper": paper_id, "saved": True})
    for path in ("/ratings", f"/tab/{tab}", "/saved"):
        assert 'class="round save" aria-pressed="true"' in client.get(path).data.decode()
    assert "<h1>Ratings</h1>" in client.get("/ratings").data.decode()


# ---------- map ----------

def test_map_shows_what_the_ranking_did(services, settings):
    from paperfeed import paper_map
    client = app.test_client()
    assert client.get("/map/data").json["tabs"] == [] and client.get("/map").status_code == 200
    teach(services, settings, "centriole", 0, count=10)
    for topic in ("ecology", "neural", "immunity"):
        teach(services, settings, topic, 1, count=8)
    ingest.run_update()
    data = client.get("/map/data").json
    focused, mixed = data["tabs"]
    stored = scores()
    for tab in (focused, mixed):
        for spot in tab["spots"]:
            score = stored[spot["paper"], tab["id"]]
            assert spot["score"] == ranking.display_score(score) and 0 <= spot["turn"] <= 1
            assert str(spot["paper"]) in data["papers"]
            if spot["reasons"]:                                     # the reasons shown add up to the score shown
                assert len(spot["reasons"]) == len(ranking.REASONS) and sum(spot["reasons"]) == spot["score"]
        assert sum(topic["picks"] for topic in tab["topics"]) == tab["picks"]
        assert tab["to_rate"] == sum(spot["to_rate"] for spot in tab["spots"])
    assert focused["picks"] == 10 and any(spot["reasons"] for spot in focused["spots"])
    # A tab made of three subjects gets subtopics that keep them apart.
    subject = {row["id"]: next((p["topic"] for p in services.papers if p["doi"] == row["doi"]), None) for row in rows("SELECT id, doi FROM papers")}
    picks = sorted((spot for spot in mixed["spots"] if spot["rating"] == 1), key=lambda spot: spot["turn"])
    around = [subject[spot["paper"]] for spot in picks]
    assert len(mixed["topics"]) >= 2 and sum(a != b for a, b in zip(around, around[1:])) <= 4
    # Rating a paper counts here too, as it does in the feed.
    other = next(spot for spot in focused["spots"] if spot["to_rate"])
    client.post("/rate", json={"paper": other["paper"], "tab": focused["id"], "rating": -1})
    after = client.get("/map/data").json["tabs"][0]
    with db.connect() as conn:
        shown = ranking.tab_view(ranking.feed_papers(conn, settings, 14), settings, focused["id"])
    now = {paper["id"]: ranking.display_score(paper["scores"][focused["id"]]) for paper in shown["papers"]}
    assert all(spot["score"] == now[spot["paper"]] for spot in after["spots"] if spot["to_rate"]) and after != focused
    assert next(spot for spot in after["spots"] if spot["paper"] == other["paper"])["rating"] == -1


def test_map_remarks_are_only_about_things_to_act_on():
    from paperfeed import paper_map
    healthy = {"picks": 12, "weeks_fetched": 6, "recent": 3, "told_apart": 0.9}
    flags = lambda **changes: paper_map.remarks({**healthy, **changes})
    assert flags() == [] and flags(told_apart=None) == [] and flags(weeks_fetched=2, recent=0) == []
    assert "Only 1 pick." in flags(picks=1)[0]
    assert "Nothing above the cutoff" in flags(recent=0)[0]
    assert "hardly better" in flags(told_apart=0.6)[0]


def test_overlapping_tabs_are_told_apart():
    import numpy as np
    rng = np.random.default_rng(0)
    axis = np.eye(40)
    def papers(count, *directions):
        made = rng.normal(size=(count, 40)) * 0.12 + sum(directions)
        return made / np.linalg.norm(made, axis=1, keepdims=True)
    subject, screen, single, elsewhere = axis[0], axis[1] * 0.6, axis[2] * 0.6, axis[3]
    vectors = np.vstack([papers(12, subject, screen), papers(12, subject, single), papers(12, elsewhere),
                         papers(5, subject, screen), papers(5, subject, single)])
    picks = {"screens": np.arange(12), "single": np.arange(12, 24), "elsewhere": np.arange(24, 36), "few": np.arange(3)}
    assert ranking.overlapping_tabs(vectors, picks) == {"screens": ["single"], "single": ["screens"], "elsewhere": []}
    lost = ranking.neighbour_penalty({"meaning": vectors}, picks["screens"], picks["single"])[0]
    assert lost[36:41].max() < 5 and lost[41:].min() > 20
    # A paper just added to the other tab is judged as if it had not been.
    moved = ranking.neighbour_penalty({"meaning": vectors}, picks["screens"], np.r_[picks["single"], 36])[0]
    assert moved[36] < 15


def test_reasons_add_up_to_the_score_you_see():
    for points in ([78, 60, 40, 15, 0], [29.3, 10, 2, 0, -6], [0.2, 0.1, 0, 0, 0]):
        assert sum(ranking.explain(points, sum(points))) == ranking.display_score(sum(points))
    assert sum(ranking.explain([-25, 0, 0, 0, -90], -115)) < 0          # shown as 0


class FakeZotero:
    """Zotero 10's local API, following its documentation."""
    def __init__(self, version=10, answer="always"):
        self.version, self.answer, self.items, self.keys, self.asked = version, answer, [], {}, 0

    def request(self, method, url, headers, timeout, json=None, params=None):
        import requests
        response = requests.Response()
        def reply(status, body=None):
            response.status_code, response._content = status, b"" if body is None else __import__("json").dumps(body).encode()
            if self.version >= 10:
                response.headers["Zotero-Server-ID"] = "server"
            return response
        path = url.removeprefix("http://localhost:23119/api/")
        if method == "GET":
            return reply(200, [{"key": i["key"], "version": i["version"], "data": i} for i in self.items] if path.endswith("items") else [])
        if headers.get("Zotero-Server-ID") != "server":
            return reply(428)
        if path == "local/authorize":
            self.asked += 1
            assert json == {"appName": "paperfeed"}
            if self.answer == "deny":
                return reply(403, {"denied": True})
            key = f"key{self.asked}"
            self.keys[key] = self.answer == "always"
            return reply(200, {"key": key, "remember": self.answer == "always"})
        if headers.get("Zotero-API-Key") not in self.keys:
            return reply(401)
        if not self.keys[headers["Zotero-API-Key"]]:
            del self.keys[headers["Zotero-API-Key"]]
        if method == "POST":
            assert len(headers["Zotero-Write-Token"]) == 32
            self.items += [{**item, "key": f"ITEM{len(self.items)}", "version": 1} for item in json]
            return reply(200, {"successful": {"0": {}}, "unchanged": {}, "failed": {}})
        item = next(i for i in self.items if path.endswith(i["key"]))
        if headers["If-Unmodified-Since-Version"] != str(item["version"]):
            return reply(412)
        item.update(json, version=item["version"] + 1)
        return reply(204)


def test_saved_papers_go_to_zotero(services, settings, monkeypatch):
    from paperfeed.sources import zotero
    ingest.run_update()
    client = app.test_client()
    paper = rows("SELECT * FROM papers WHERE doi != '' AND kind='preprint' LIMIT 1")[0]
    client.post("/save", json={"paper": paper["id"], "saved": True})
    assert b"Add to Zotero" in client.get("/saved").data and b"In Zotero" not in client.get("/saved").data
    def add(collection, fake):
        monkeypatch.setattr(zotero.requests, "request", fake.request)
        return client.post("/zotero/add", json={"paper": paper["id"], "collection": collection}).json
    fake = FakeZotero()
    assert add("AAA", fake) == {"already": False} and add("AAA", fake) == {"already": True}
    assert b"Add to Zotero" not in client.get("/saved").data and b"In Zotero" in client.get("/saved").data
    with db.connect() as conn:                                      # added before the app kept track
        conn.execute("DELETE FROM in_zotero")
    assert client.post("/zotero/find", json={}).json == {"found": [paper["id"]]} and b"In Zotero" in client.get("/saved").data
    assert client.post("/zotero/find", json={}).json == {"found": []}
    assert add("BBB", fake) == {"already": False}                   # filed there too, not duplicated
    item, = fake.items
    assert item["collections"] == ["AAA", "BBB"] and item["itemType"] == "preprint" and item["DOI"] == paper["doi"]
    assert "repository" in item and "publicationTitle" not in item and fake.asked == 1
    fake.keys.clear()                                               # "Clear Write Authorizations" in Zotero
    assert add("CCC", fake) == {"already": False} and fake.asked == 2
    once = FakeZotero(answer="once")
    add("AAA", once), add("BBB", once)
    assert once.asked == 2 and once.items[0]["collections"] == ["AAA", "BBB"]
    with db.connect() as conn:
        db.set_meta(conn, "zotero_key", "")
    assert "Always Allow" in add("AAA", FakeZotero(answer="deny"))["error"]
    assert "Zotero 10" in add("AAA", FakeZotero(version=7))["error"]


def test_zotero_author_names():
    from paperfeed.sources.zotero import creator
    split = lambda name: tuple(creator(name).get(part) for part in ("firstName", "lastName", "name"))
    assert split("Cesar de la Fuente-Nunez") == ("Cesar", "de la Fuente-Nunez", None)
    assert split("Marcelo D T Torres") == ("Marcelo D T", "Torres", None) and split("John Smith Jr") == ("John", "Smith Jr", None)
    assert split("Consortium") == (None, None, "Consortium")


def test_map_names_are_written_as_authors_write_them():
    import numpy as np
    from paperfeed import paper_map, embed
    texts = ["Deep mutational scanning of EmrE", "We used deep mutational scanning on EmrE and NorA", "Deep mutational scanning (DMS) works",
             "The transporter EmrE in Escherichia coli", "Growth of Escherichia coli", "High-throughput work", "A high-throughput screen"]
    words, names, _ = embed.tfidf(texts)
    vocabulary = paper_map.Vocabulary([{"title": text, "abstract": ""} for text in texts], words, names)
    spelled = [vocabulary.spell(list(names).index(name), name) for name in ("emre", "escherichia coli", "high throughput")]
    assert spelled == ["EmrE", "Escherichia coli", "high-throughput"] or spelled == ["EmrE", "Escherichia coli", "High-throughput"]
    assert "EmrE" in vocabulary.best(np.asarray((words > 0).mean(axis=0)).ravel(), 8)


def test_own_numerics_match_scikit_learn():
    import numpy as np
    from sklearn.decomposition import TruncatedSVD
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from paperfeed import embed
    rng = np.random.default_rng(0)
    vocabulary = [f"word{i}" for i in range(300)]
    texts = [" ".join(rng.choice(vocabulary, 40)) + " and the EmrE pump" for _ in range(120)]
    theirs = TfidfVectorizer(sublinear_tf=True, stop_words="english", ngram_range=(1, 2), min_df=2)
    expected = theirs.fit_transform(texts)
    words, names, weigh = embed.tfidf(texts)
    assert list(names) == list(theirs.get_feature_names_out()) and np.allclose(words.toarray(), expected.toarray())
    assert np.allclose(weigh(["word1 word2 unheard"]).toarray(), theirs.transform(["word1 word2 unheard"]).toarray())
    condensed = TruncatedSVD(20, random_state=0).fit_transform(expected)
    own = features.condense(words, 20)
    assert np.allclose(own @ own.T, condensed @ condensed.T, atol=1e-4)
    labels = (rng.random(120) < 0.3).astype(float)
    weights = rng.random(120)
    model = LogisticRegression(C=2, tol=1e-8, max_iter=5000).fit(condensed, labels, sample_weight=weights)
    fitted = features.logistic(condensed, labels, weights, 2)
    assert np.allclose(features.decide(condensed, fitted), model.decision_function(condensed), atol=0.01)


def test_a_feed_page_is_sent_again_only_when_something_changed(services, settings):
    teach(services, settings, "centriole", tab=0)
    ingest.run_update()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    address = f"/tab/{tab}?days=30"
    client.get(address)
    page = client.get(address)
    again = lambda: client.get(address, headers={"If-None-Match": page.headers["ETag"]}).status_code
    assert again() == 304
    paper = next(paper_id for paper_id, tab_id in scores() if tab_id == tab)
    client.post("/rate", json={"paper": paper, "tab": tab, "rating": 1})
    assert again() == 200


def test_reranking_reuses_only_what_did_not_change(services, settings):
    teach(services, settings, "centriole", tab=0)
    teach(services, settings, "imaging", tab=1)
    ingest.run_update()
    first, second = [tab["id"] for tab in settings["tabs"]]
    kept = ranking.outcomes[second][1]
    paper = min(scores().items(), key=lambda entry: entry[1] if entry[0][1] == first else 1e9)[0][0]
    client = app.test_client()
    client.post("/rate", json={"paper": paper, "tab": first, "rating": 1})
    client.post("/rerank", json={})
    assert ranking.outcomes[second][1] is kept
    reused = scores()
    ranking.ready.clear()           # as after a restart
    client.post("/rerank", json={})
    assert scores() == pytest.approx(reused, abs=1e-6)


def test_requests_stay_within_each_services_limit(monkeypatch):
    import threading
    from paperfeed.sources import http
    lock, busy, most = threading.Lock(), {}, {}

    class Reply:
        ok = True

    def request(method, url, **kwargs):
        name = url.split("/")[2] + ("" if "mailto" in (kwargs.get("params") or {}) else " anonymous")
        with lock:
            busy[name] = busy.get(name, 0) + 1
            most[name] = max(most.get(name, 0), busy[name])
        threading.Event().wait(0.02)
        with lock:
            busy[name] -= 1
        return Reply()

    monkeypatch.setattr(http.session, "request", request)
    monkeypatch.setattr(http, "wait_turn", lambda name: None)
    for params in ({}, {"mailto": "a@b.org"}):
        http.together(lambda n: http.request("GET", "https://api.crossref.org/works", params=params), range(9))
    http.together(lambda n: http.request("GET", "https://api.biorxiv.org/details"), range(20))
    assert most["api.crossref.org anonymous"] == 1 and most["api.crossref.org"] <= 3 and most["api.biorxiv.org anonymous"] <= 6


def test_a_page_missing_from_biorxiv_is_an_error(services, settings, monkeypatch):
    from paperfeed.sources import biorxiv
    everything = [{"n": n} for n in range(95)]

    def page(path, cursor, params=None):
        return everything[cursor:cursor + 30], 95
    monkeypatch.setattr(biorxiv, "page", page)
    assert biorxiv.pages("x") == everything
    monkeypatch.setattr(biorxiv, "page", lambda path, cursor, params=None: ([], 95) if cursor == 60 else page(path, cursor))
    with pytest.raises(SourceError):
        biorxiv.pages("x")


# ---------- a small database ----------

def database_before_2(folder, papers=600):
    import hashlib
    from pathlib import Path
    import numpy as np
    conn = sqlite3.connect(folder / "paperfeed.sqlite")
    conn.executescript((Path(__file__).parent / "schema_before_2.sql").read_text())
    rng = np.random.default_rng(0)
    model = settings_file.load()["model"]
    for n in range(1, papers + 1):
        title = f"A study of protein number {n} in many cells"
        abstract = "" if n % 10 == 0 else f"Here we show, with \u03b2-lactam {n}, that the protein is needed. " * 3 + str(rng.random())
        conn.execute("INSERT INTO papers (id, doi, title, title_key, abstract, authors, kind, seen_date, feed_date, status, saved) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (n, f"10.1/{n}", title, text.title_key(title), abstract, '["A B"]', "journal", "2026-12-01", "2026-12-01", ("candidate", "library", "filtered")[n % 3], n % 2))
        conn.execute("INSERT INTO embeddings VALUES (?,?,?,?)", (n, model, hashlib.sha1(f"{title}. {abstract}".strip().encode()).hexdigest(),
                                                                 (rng.normal(size=32) / 6).astype(np.float32).tobytes()))
        conn.executemany("INSERT INTO refs VALUES (?,?)", [(n, f"W{work}") for work in {n + 7_000_000_000, 5, *map(int, rng.integers(0, 2**32, 5))}])
        conn.execute("INSERT INTO scores VALUES (?,?,?,?)", (n, "tab", n / 7, 1))
        conn.execute("INSERT INTO reasons VALUES (?,?,?)", (n, "tab", json.dumps([1.5, -2.0, 0.3, 90.1, 0.0, 0.0, -45.2])))
    conn.execute("INSERT INTO examples VALUES (3, 'tab', 1, 'seed', '2025-01-01'), (4, 'tab', -1, 'rating', '2026-01-01')")
    conn.execute("INSERT INTO described VALUES (?,?,?)", (hashlib.sha1(b"protein folding").hexdigest(), model, np.ones(32, dtype=np.float32).tobytes()))
    conn.commit()
    tables = {name: conn.execute(f"SELECT * FROM {name}").fetchall() for name in ("papers", "refs", "examples", "scores", "embeddings")}
    conn.close()
    return tables


NOW_CALLED = {"candidate": "feed", "library": "imported", "filtered": "dropped"}


def before_version_8(version):
    """Give the test database the names it had before version 8, and that version number."""
    db.close_all()
    conn = sqlite3.connect(db.data_dir() / "paperfeed.sqlite")
    conn.execute("ALTER TABLE ratings RENAME TO examples")
    conn.execute("ALTER TABLE examples RENAME COLUMN rating TO label")
    conn.execute("ALTER TABLE papers RENAME COLUMN drop_reason TO filter_reason")
    for old, new in NOW_CALLED.items():
        conn.execute("UPDATE papers SET status=? WHERE status=?", (old, new))
    for old, new in (("seed", "import"), ("rating", "feed"), ("missed", "seek")):
        conn.execute("UPDATE examples SET origin=? WHERE origin=?", (old, new))
    conn.execute(f"PRAGMA user_version={version}")
    conn.commit()
    conn.close()


def test_upgrade_to_version_8_renames_and_keeps_everything(services, settings):
    ingest.run_update()
    teach(services, settings, "centriole", 0)
    first, second = (tab["id"] for tab in settings["tabs"])
    with db.connect() as conn:
        some = [row["id"] for row in conn.execute("SELECT id FROM papers WHERE status='feed' ORDER BY id DESC LIMIT 3")]
        set_rating(conn, some[0], first, -1, "feed")
        set_rating(conn, some[1], second, 1, "seek")
        conn.execute("INSERT INTO skipped VALUES (?,?)", (some[2], second))
        conn.execute("UPDATE papers SET status='dropped', drop_reason='type: Editorial' WHERE id=(SELECT min(id) FROM papers WHERE status='feed')")
    ranking.rank_if_stale()
    everything = lambda: {name: [tuple(row) for row in rows(f"SELECT * FROM {name}")] for name in ("papers", "ratings", "skipped", "rankings")}
    before, scored, settings = everything(), scores(), settings_file.load()
    assert {row[3] for row in before["ratings"]} == {"import", "feed", "seek"} and scored
    path = db.data_dir() / "settings.json"
    old = json.loads(path.read_text())
    for name, former in (("cutoff", "show_above"), ("wildcards", "explore_number"), ("look_back_days", "first_days")):
        old[former] = old.pop(name)
    old |= {"show_above": 63, "explore_number": 4, "first_days": 45}
    old["tabs"][0] |= {"include_terms": ["cell"], "exclude_terms": ["plant"], "cutoff": 71}
    for tab in old["tabs"]:
        del tab["required_terms"], tab["excluded_terms"]
    path.write_text(json.dumps(old))
    before_version_8(7)
    db.create_tables()
    assert everything() == before and scores() == scored
    now = json.loads(path.read_text())
    assert (now["cutoff"], now["wildcards"], now["look_back_days"]) == (63, 4, 45) and not {"show_above", "explore_number", "first_days"} & set(now)
    assert now["tabs"][0]["required_terms"] == ["cell"] and now["tabs"][0]["excluded_terms"] == ["plant"] and now["tabs"][0]["cutoff"] == 71
    assert now["tabs"][1]["required_terms"] == [] and "include_terms" not in now["tabs"][0]
    backup = sqlite3.connect(db.data_dir() / "paperfeed-before-upgrade.sqlite")
    assert backup.execute("SELECT count(*) FROM examples").fetchone()[0] == len(before["ratings"])
    assert json.loads((db.data_dir() / "settings-before-upgrade.json").read_text()) == old
    db.close_all()
    db.create_tables()                              # the next start changes nothing
    assert everything() == before


def test_upgrade_keeps_everything(monkeypatch, tmp_path):
    import numpy as np
    from paperfeed import embed
    monkeypatch.setenv("PAPERFEED_DATA", str(tmp_path))
    before = database_before_2(tmp_path)
    size = (tmp_path / "paperfeed.sqlite").stat().st_size
    settings_file.save({**settings_file.load(), "tabs": [settings_file.new_tab("Proteins", "protein folding")]})
    db.create_tables()
    assert rows("SELECT made_from FROM described")[0][0] == embed.fingerprint(settings_file.load()["model"], "protein folding")
    assert [tuple(row)[:4] + tuple(row)[5:] for row in rows("SELECT * FROM papers")] == [
        tuple(NOW_CALLED.get(value, value) for value in row[:4] + row[5:]) for row in before["papers"]]
    assert [tuple(row) for row in rows("SELECT * FROM ratings")] == [(3, "tab", 1, "import", "2025-01-01"), (4, "tab", -1, "feed", "2026-01-01")]
    assert not scores() and rows("SELECT value FROM meta WHERE key='stale'")[0][0] == "1"          # made again by the next update
    cited = {(row["paper_id"], f"W{work}") for row in rows("SELECT * FROM citations") for work in db.unpack_works(row["works"])}
    assert cited == set(before["refs"])
    exact = np.array([np.frombuffer(row[3], dtype=np.float32) for row in before["embeddings"]])
    exact /= np.linalg.norm(exact, axis=1, keepdims=True)
    stored = rows("SELECT * FROM vectors")
    assert np.abs(embed.restore([row["vector"] for row in stored]) - exact).max() < 0.005
    first = rows("SELECT title, abstract FROM papers WHERE id=1")[0]
    assert stored[0]["made_from"] == embed.fingerprint(settings_file.load()["model"], embed.paper_text(first))      # so nothing is read again
    assert (tmp_path / "paperfeed.sqlite").stat().st_size < size / 2 and (tmp_path / "paperfeed-before-upgrade.sqlite").exists()
    db.create_tables()                              # the next start changes nothing
    assert len(rows("SELECT * FROM papers")) == 600


def test_rankings_of_earlier_versions_are_made_again(services, settings, monkeypatch):
    from paperfeed import web
    teach(services, settings, "centriole", tab=0)
    ingest.run_update()
    before, examples = scores(), [tuple(row) for row in rows("SELECT * FROM ratings")]
    started = []
    monkeypatch.setattr(web, "start_update", lambda: started.append(1))
    web.update_if_due()
    assert not started
    for version, tables in ((2, ("scores", "settled")), (3, ("resorted",)), (5, ())):
        with db.connect() as conn:
            for name in tables:
                conn.execute(f"CREATE TABLE {name} (paper_id INTEGER)")
        before_version_8(version)
        db.create_tables()
        assert not scores() and [tuple(row) for row in rows("SELECT * FROM ratings")] == examples
        assert not rows("SELECT 1 FROM sqlite_master WHERE name IN ('scores', 'settled', 'resorted')")
        web.update_if_due()
        ranking.rank_if_stale()
        assert scores() == before
    assert len(started) == 3


# ---------- a service that says there were too many requests ----------

class Answer:
    def __init__(self, status, text="{}", headers=None):
        self.status_code, self.text, self.headers, self.ok = status, text, headers or {}, status == 200


def test_too_many_requests_makes_everything_wait(monkeypatch):
    clock, asked = [0.0], []
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(http.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(http, "next_call", {})
    answers = [Answer(429), Answer(429, headers={"Retry-After": "40"}), Answer(404, "cursor-invalid"), Answer(200), Answer(200)]
    monkeypatch.setattr(http.session, "request", lambda *args, **kwargs: (asked.append(clock[0]), answers[len(asked) - 1])[1])
    works = "https://api.crossref.org/works"
    assert http.request("GET", works, params={"mailto": "a@b.c"}).ok
    assert asked[1] - asked[0] == http.PAUSES[0] and asked[2] - asked[1] == 40 and asked[3] - asked[2] < 10
    http.hold_off("api.crossref.org", 30)           # as another thread would
    before = clock[0]
    assert http.request("GET", works, params={"mailto": "a@b.c"}).ok and asked[-1] - before == 30
    monkeypatch.setattr(http.session, "request", lambda *args, **kwargs: (asked.append(0), Answer(404, "no such thing"))[1])
    count = len(asked)
    with pytest.raises(SourceError):
        http.request("GET", works)
    assert len(asked) == count + 1                  # not worth asking again


def test_a_failed_source_is_not_asked_for_the_rest(services, settings, monkeypatch):
    settings["look_back_days"] = 90
    settings_file.save(settings)
    asked = []

    def fail(keys, start, end, previous):
        asked.append(start)
        threading.Event().wait(0.1)
        raise SourceError("no")

    monkeypatch.setattr(ingest, "FETCH_AT_ONCE", 1)
    ingest.collect(ingest.plan("crossref", "Crossref", ["a"], fail, settings), settings, lambda message: None)
    assert len(asked) < 5 and len(rows("SELECT * FROM fetches")) == 1


# ---------- one paper, several records ----------

NAMES = ["Ann Berg", "Carl Dahl", "Eva Falk"]
TEXT = ("Bacterial transporters export structurally unrelated antibiotics through conformational cycling. Mutating peripheral residues "
        "broadens substrate selection without abolishing proton coupling, suggesting distributed specificity determinants across helices. ")


def version(doi, title, kind="journal", abstract=TEXT, authors=NAMES, day=1, **more):
    source = "biorxiv" if kind == "preprint" else "crossref"
    more = {"category": "cell biology"} if kind == "preprint" else {"issns": ["0092-8674"], **more}
    return text.record(doi=doi, title=title, abstract=abstract, authors=authors, kind=kind, source=source, journal="X",
                       seen_date=str(date.today() - timedelta(days=day)), **more)


def add(*papers):
    with db.connect() as conn:
        ids = [ingest.store(conn, paper)[0] for paper in papers]
        ingest.link_versions(conn, [])
        db.mark_stale(conn)
    return ids


def test_a_retitled_preprint_is_linked(services, settings):
    preprint, journal = add(version("10.64898/2026.12.01.000001", "Peripheral mutations underlie promiscuous transport", "preprint", day=5),
                            version("10.1016/j.x.1", "Peripheral positions encode transport specificity"))
    other_text = "Yeast chromosomes segregate faithfully because kinetochores sense tension while cohesin resists microtubule pulling forces, " \
                 "which prevents premature separation during metaphase; removing securin accelerates anaphase onset considerably."
    same_lab, = add(version("10.64898/2026.12.01.000002", "A different study by the same people", "preprint", abstract=other_text))
    others, = add(version("10.64898/2026.12.01.000003", "The same words by other people", "preprint", authors=["Gus Holm", "Ida Juhl"]))
    with db.connect() as conn:
        assert ranking.shown_instead(conn) == {preprint: journal, journal: journal}
    assert rows("SELECT published_doi FROM papers WHERE id=?", same_lab)[0][0] == rows("SELECT published_doi FROM papers WHERE id=?", others)[0][0] == ""


def test_versions_with_their_own_doi_are_one_record(services):
    title = "Environmental dynamics shape how people learn"
    first, = add(version("10.7554/elife.110137", title))
    assert add(version("10.7554/elife.110137.3", title)) == [first]
    numbered = add(version("10.5555/journal.1", "First of several numbered papers here"), version(
        "10.5555/journal.2", "Second of several numbered papers here", abstract="Nothing alike."))
    assert len(set(numbered)) == 2


def test_two_records_of_a_paper_count_as_one(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    tab, client = settings["tabs"][0]["id"], app.test_client()
    title = "Centriole duplication is limited by a scaffold protein"
    preprint, journal = add(version("10.64898/2026.12.01.000001", title, "preprint", day=5), version("10.1016/j.x.1", title))
    client.post("/rerank")
    with db.connect() as conn:
        listed = {paper["id"] for paper in ranking.feed_papers(conn, settings, 14)}
    assert journal in listed and preprint not in listed
    client.post("/save", json={"paper": preprint, "saved": True})
    page = client.get("/saved").text
    assert f'data-paper="{journal}"' in page and f'data-paper="{preprint}"' not in page
    client.post("/save", json={"paper": journal, "saved": False})
    assert not rows("SELECT 1 FROM papers WHERE saved=1")

    with db.connect() as conn:                  # both imported as picks, as could happen before
        for paper_id in (preprint, journal):
            conn.execute("INSERT INTO ratings VALUES (?,?,1,'import','2026-12-01')", (paper_id, tab))
        db.mark_stale(conn)
        assert [row["id"] for row in ranking.list_rated(conn, tab, 1)].count(journal) == 1
        assert preprint not in [row["id"] for row in ranking.list_rated(conn, tab, 1)]
    client.post("/rerank")
    with db.connect() as conn:
        picks, aside = ranking.one_per_paper(conn, ranking.ready, tab)
    assert preprint not in [row["paper_id"] for row in picks] and aside.tolist() == [ranking.ready["position"][preprint]]
    assert preprint not in {spot["paper"] for each in client.get("/map/data").json["tabs"] for spot in each["spots"]}
    client.post("/rate", json={"paper": journal, "tab": tab, "rating": 0})
    assert not rows("SELECT 1 FROM ratings WHERE paper_id IN (?,?)", preprint, journal)


# ---------- looking back further ----------

def test_raising_the_look_back_fetches_older_papers(services, settings):
    ingest.run_update()
    first = rows("SELECT min(feed_date) FROM papers WHERE status='feed'")[0][0]
    settings["look_back_days"] = 40
    settings_file.save(settings)
    with db.connect() as conn:
        earlier = [window for window in ingest.windows(conn, "biorxiv", ["cell biology"], settings)][1:]
        chunks = ingest.plan("biorxiv", "", ["cell biology"], None, settings)
    assert earlier == [(["cell biology"], date.today() - timedelta(days=40), date.today() - timedelta(days=15), "")]
    older = [chunk for chunk in chunks if not chunk["previous"]]
    assert [chunk["stop"] for chunk in older] == sorted((chunk["stop"] for chunk in older), reverse=True)     # so a failure leaves no gap
    ingest.run_update()
    dates = [row[0] for row in rows("SELECT feed_date FROM papers WHERE status='feed'")]
    assert min(dates) < first and min(dates) >= str(date.today() - timedelta(days=40))
    assert rows("SELECT max(start) FROM coverage")[0][0] == str(date.today() - timedelta(days=40))
    client = app.test_client()
    page = lambda: get_page(client, f"/tab/{settings['tabs'][0]['id']}?days=200").text
    assert "Last 200 days" not in page()
    settings_file.save({**settings, "look_back_days": 200})
    assert "Last 180 days" in page() and "Last 200 days" in page()
    assert ranking.pool_days(settings_file.load()) == 230


def test_a_failed_upgrade_changes_nothing(monkeypatch, tmp_path):
    from paperfeed import upgrade
    monkeypatch.setenv("PAPERFEED_DATA", str(tmp_path))
    before = database_before_2(tmp_path)

    def fail(*args):
        raise RuntimeError("no")
    monkeypatch.setattr(upgrade, "check", fail)
    with pytest.raises(RuntimeError):
        db.create_tables()
    conn = sqlite3.connect(tmp_path / "paperfeed.sqlite")
    assert all(conn.execute(f"SELECT * FROM {name}").fetchall() == old for name, old in before.items())
    conn.close()
    monkeypatch.undo()
    monkeypatch.setenv("PAPERFEED_DATA", str(tmp_path))
    db.create_tables()                              # and it can be tried again
    assert len(rows("SELECT * FROM papers")) == 600 and rows("SELECT * FROM dictionary")


def test_abstracts_survive_packing(services):
    for abstract in ("", "x", "x ray", "\u03b2-lactam \u2192 \U0001f9ec " * 50):
        assert db.unpack(db.pack(abstract)) == abstract
    with db.connect() as conn:
        for n in range(520):
            ingest.store(conn, text.record(title=f"Paper number {n} about cells", abstract=f"We found that the cells divide {n} times."))
    db.create_tables()                              # enough abstracts by now to learn phrases from
    assert rows("SELECT * FROM dictionary")
    assert rows("SELECT abstract FROM papers WHERE id=7")[0]["abstract"] == "We found that the cells divide 6 times."
    db.in_use.clear(), db.dictionaries.clear()      # as in a new process
    assert rows("SELECT abstract FROM papers WHERE id=7")[0]["abstract"] == "We found that the cells divide 6 times."


def test_only_what_can_be_made_again_is_dropped(services, settings):
    teach(services, settings, "centriole", tab=0)
    ingest.run_update()
    tab, example = settings["tabs"][0]["id"], rows("SELECT paper_id FROM ratings")[0]["paper_id"]
    old = rows("SELECT id FROM papers WHERE status='feed' AND id IN (SELECT paper_id FROM citations) AND id NOT IN (SELECT paper_id FROM ratings)")[0]["id"]
    with db.connect() as conn:
        conn.execute("UPDATE papers SET feed_date='2020-01-01', seen_date='2020-01-01' WHERE id IN (?,?)", (old, example))
        db.mark_stale(conn)
    ranking.rank_if_stale()
    count = lambda table, paper: rows(f"SELECT count(*) FROM {table} WHERE paper_id=?", paper)[0][0]
    assert (old, tab) not in scores() and not count("citations", old) and (example, tab) in scores() and count("citations", example)
    assert rows("SELECT abstract FROM papers WHERE id=?", old)[0]["abstract"]
    client = app.test_client()
    client.post("/rate", json={"paper": old, "tab": tab, "rating": 1})
    client.post("/rerank", json={})
    assert (old, tab) in scores() and count("citations", old)         # needed again, so fetched again


def test_the_map_of_all_papers(services, settings):
    import numpy as np
    from paperfeed import paper_map
    client = app.test_client()
    assert client.get("/map/space").json == {"spots": [], "regions": [], "papers": {}}
    teach(services, settings, "centriole", 0, count=8)
    ingest.run_update()
    data = client.get("/map/space").json
    spots = {spot[0]: spot for spot in data["spots"]}
    assert len(spots) == len(data["papers"]) and all(0 <= spot[1] <= 1 and 0 <= spot[2] <= 1 for spot in spots.values())
    tab = settings["tabs"][0]["id"]
    picks = {row["paper_id"] for row in rows("SELECT paper_id FROM ratings")}
    assert {i for i, spot in spots.items() if spot[5] == 1} == picks and all(spots[i][3] == tab for i in picks)
    assert all(spot[4] >= settings["cutoff"] for spot in spots.values() if spot[5] == 2)
    # Similar papers are near each other
    subject = {p["doi"]: p["topic"] for p in services.papers}
    own = [i for i in spots if subject.get(data["papers"][str(i)]["doi"]) == "centriole"]
    place = lambda some: np.array([spots[i][1:3] for i in some])
    middle = np.median(place(own), axis=0)
    away = lambda some: np.median(np.linalg.norm(place(some) - middle, axis=1))
    assert away(own) < 0.6 * away([i for i in spots if i not in own])
    # A rating moves nothing, and a paper that is new goes next to those like it without moving the rest
    other = next(i for i in spots if i not in picks)
    client.post("/rate", json={"paper": other, "tab": tab, "rating": -1})
    again = {spot[0]: spot for spot in client.get("/map/space").json["spots"]}
    assert again[other][5] == -1 and all(again[i][1:3] == spots[i][1:3] for i in spots)
    with db.connect() as conn:
        before = {row["paper_id"]: (row["x"], row["y"]) for row in conn.execute("SELECT * FROM places")}
        conn.execute("DELETE FROM places WHERE paper_id=?", (own[0],))
    after = {row["paper_id"]: (row["x"], row["y"]) for row in rows("SELECT * FROM places")}
    client.post("/rate", json={"paper": other, "tab": tab, "rating": 0})
    client.get("/map/space")
    after = {row["paper_id"]: (row["x"], row["y"]) for row in rows("SELECT * FROM places")}
    assert all(after[i] == before[i] for i in before if i != own[0])
    spread = np.ptp(np.array(list(before.values())), axis=0).max()
    assert min(np.hypot(*np.subtract(after[own[0]], after[i])) for i in own[1:]) < 0.1 * spread


def test_an_open_abstract_shows_every_tab(services, settings):
    ingest.run_update()
    teach(services, settings, "centriole", 0)
    ranking.rank_if_stale()
    first, second = [tab["id"] for tab in settings["tabs"][:2]]
    paper_id = rows("SELECT id FROM papers WHERE status='feed' AND id NOT IN (SELECT paper_id FROM ratings) LIMIT 1")[0][0]
    with app.test_client() as client:
        assert client.get("/paper/999999").status_code == 404
        page = client.get(f"/paper/{paper_id}").text
        assert all(f'data-tab="{tab["id"]}"' in page for tab in settings["tabs"]) and 'aria-pressed="true"' not in page
        client.post("/rate", json={"paper": paper_id, "tab": second, "rating": -1})
        client.post("/skip", json={"paper": paper_id, "tab": first, "skipped": True})
        assert client.get(f"/paper/{paper_id}").text.count('aria-pressed="true"') == 2
        client.post("/save", json={"paper": paper_id, "saved": True})
        assert all('class="in-tabs"' in client.get(path).text for path in ("/saved", "/ratings"))
    with db.connect() as conn:
        places = {place["tab"]["id"]: place for place in ranking.in_each_tab(conn, settings, paper_id)}
    assert places[first]["score"] == pytest.approx(scores()[paper_id, first]) and places[second]["rating"] == -1


def test_a_tab_that_filters_a_paper_out_says_so(services, settings):
    ingest.run_update()
    teach(services, settings, "centriole", 0)
    paper_id, title = rows("SELECT id, title FROM papers WHERE id IN (SELECT paper_id FROM ratings)")[0]
    settings["tabs"][0]["excluded_terms"] = [title.split()[0]]
    settings_file.save(settings)
    ranking.rank_if_stale()
    with db.connect() as conn:
        place = ranking.in_each_tab(conn, settings, paper_id)[0]
    assert place["filtered"] and place["score"] is None and place["rating"] == 1


def test_stats_count_what_was_rated(services, settings):
    ingest.run_update()
    teach(services, settings, "centriole", 0, count=12)
    ranking.rank_if_stale()
    tab_id = settings["tabs"][0]["id"]
    with db.connect() as conn:
        view = ranking.tab_view(ranking.feed_papers(conn, settings, 30), settings, tab_id)
        stats = ranking.spread(conn, settings, view["papers"], tab_id)
    picks = sorted((ranking.display_score(scores()[row["paper_id"], tab_id]) for row in rows("SELECT paper_id FROM ratings")), reverse=True)
    assert stats["count"]["picks"] == sum(stats["bins"]["picks"]) == len(picks) >= 10 and stats["count"]["unrated"] == len(view["papers"])
    assert stats["above"]["unrated"] == view["above"] and sum(score >= stats["most"] for score in picks) >= 0.9 * len(picks)
    assert 'id="stats-panel"' in get_page(app.test_client(), f"/tab/{tab_id}").text


def test_skipping_counts_for_one_tab(services, settings):
    ingest.run_update()
    teach(services, settings, "centriole", 0)
    ranking.rank_if_stale()
    first, second = [tab["id"] for tab in settings["tabs"][:2]]
    client = app.test_client()
    with db.connect() as conn:
        paper_id = feed(conn, settings, first, 14)["papers"][0]["id"]
    state = lambda: ({tab_id: label for tab_id, label in rows("SELECT tab_id, rating FROM ratings WHERE paper_id=?", paper_id)},
                     {tab_id for tab_id, in rows("SELECT tab_id FROM skipped WHERE paper_id=?", paper_id)})
    client.post("/skip", json={"paper": paper_id, "tab": first, "skipped": True})
    client.post("/rate", json={"paper": paper_id, "tab": second, "rating": 1})
    assert state() == ({second: 1}, {first})
    with db.connect() as conn:
        paper = next(paper for paper in ranking.feed_papers(conn, settings, 14) if paper["id"] == paper_id)
        assert ranking.is_rated(paper, first) and paper["skipped"] == {first}
        assert {place["tab"]["id"]: place["rating"] for place in ranking.in_each_tab(conn, settings, paper_id)}[first] == "skip"
    client.post("/skip", json={"paper": paper_id, "tab": second, "skipped": True})      # one choice per tab: the last one counts
    client.post("/rate", json={"paper": paper_id, "tab": first, "rating": -1})
    assert state() == ({first: -1}, {second})
    client.post("/rate", json={"paper": paper_id, "tab": second, "rating": 0})
    assert state() == ({first: -1}, set())
    assert client.post("/skip", json={"paper": paper_id, "tab": "gone", "skipped": True}).status_code == 400
    assert "you skipped it" not in seek.diagnose("", settings, paper_id=paper_id)["explanation"]


def test_papers_skipped_before_version_7_stay_hidden_everywhere(services, settings):
    ingest.run_update()
    teach(services, settings, "centriole", 0)
    ranking.rank_if_stale()
    paper_id, before = rows("SELECT id FROM papers WHERE status='feed'")[0][0], scores()
    db.close_all()
    before_version_8(6)
    old = sqlite3.connect(db.data_dir() / "paperfeed.sqlite")
    old.executescript(f"DROP TABLE skipped; CREATE TABLE skipped (paper_id INTEGER PRIMARY KEY); INSERT INTO skipped VALUES ({paper_id})")
    old.close()
    db.create_tables()
    assert {tuple(row) for row in rows("SELECT * FROM skipped")} == {(paper_id, tab["id"]) for tab in settings["tabs"]}
    assert before and scores() == before and rows("PRAGMA user_version")[0][0] == db.VERSION      # no need to rank again


def test_best_cutoff_separates_picks_from_rejects():
    picks, rejects = [70, 72, 75, 78, 80, 81, 82, 84, 85, 86], [20, 25, 30, 35, 40, 45, 48, 50, 52, 54]
    assert 55 <= ranking.best_cutoff(picks, rejects) <= 70
    assert ranking.best_cutoff(picks, rejects) == ranking.best_cutoff(picks, rejects * 10)      # many rejects do not raise it
    assert ranking.best_cutoff(picks[:9], rejects) is None and ranking.best_cutoff(picks, rejects[:9]) is None


def test_the_cutoff_can_be_set_from_the_feed(services, settings, monkeypatch):
    ingest.run_update()
    teach(services, settings, "centriole", 0, count=12)
    ranking.rank_if_stale()
    client, tab = app.test_client(), settings["tabs"][0]["id"]
    own = lambda: settings_file.load()["tabs"][0]["cutoff"]
    assert client.post("/cutoff", json={"tab": tab, "cutoff": 99}).get_json() == {"cutoff": 99} and own() == 99
    assert shown_ids(client, tab)[0] == [] and rows("SELECT value FROM meta WHERE key='stale'")[0][0] == "0"        # nothing to rank again
    assert client.post("/cutoff", json={"tab": tab, "cutoff": "auto"}).status_code == 400 and own() == 99           # no rejects yet
    monkeypatch.setattr(ranking, "best_cutoff", lambda picks, rejects: 42)
    assert client.post("/cutoff", json={"tab": tab, "cutoff": "auto"}).get_json() == {"cutoff": 42} and own() == 42
    client.post("/cutoff", json={"tab": tab, "cutoff": None})
    assert own() is None and client.post("/cutoff", json={"tab": "gone", "cutoff": 50}).status_code == 400


# ---------- tabs that follow authors ----------

ADA, BOB = "A5000000001", "A5000000002"


def follow(settings, *people):
    values = settings_file.load()
    values["tabs"].append(settings_file.new_tab("People", authors=[{"id": key, "name": name} for key, name in people]))
    settings_file.save(values)
    return values["tabs"][-1]["id"]


def written(number, by, day, **changes):
    return {"number": number, "title": f"Work number {number} on fluoride channels and their many uses", "by": by,
            "date": str(date.today() - timedelta(days=day)), "type": "article", "journal": "Journal of Obscure Results", "issn": ["1111-2222"], **changes}


def test_authors_are_found_by_name_or_orcid(services, settings):
    client = app.test_client()
    services.people = [("A5000000001", "Ada B. Example", "0000-0001-0000-0001"), ("A5000000002", "Ada Other", "0000-0001-0000-0002")]
    found = client.get("/authors/search?q=ada").json["authors"]
    assert [each["id"] for each in found] == [ADA, BOB] and found[0]["about"] == "Example University, 1,234 works, Transporters"
    assert [each["id"] for each in client.get("/authors/search?q=https://orcid.org/0000-0001-0000-0002").json["authors"]] == [BOB]


def test_an_author_tab_lists_everything_by_them_latest_first(services, settings):
    from paperfeed import paper_map
    known = services.paper("centriole")                     # in a journal that is followed, so it arrives twice and is merged
    services.works = [written(1, [ADA], 9), written(2, [BOB, ADA], 2), written(3, ["A5000000003"], 1), written(4, [ADA], 3, type="dataset"),
                      written(5, [BOB], 4, type="editorial"), written(6, [ADA], 5, title=known["title"], doi=known["doi"]),
                      written(7, [ADA], 6, title="Correction to: Work number 1 on fluoride channels"), written(8, [ADA], -30)]
    tab = follow(settings, (ADA, "Ada"), (BOB, "Bob"))
    teach(services, settings, "centriole", 0)
    before = app.test_client().get(f"/tab/{tab}?days=90").data.decode()
    assert "Update to collect papers by Ada, Bob." in before
    ingest.run_update()
    values = settings_file.load()

    def listed():
        with db.connect() as conn:
            return [(paper["id"], paper["by"][tab]) for paper in ranking.tab_view(ranking.feed_papers(conn, values, 90), values, tab)["papers"]]
    numbers = [paper_row(f"10.7777/w{n}")["id"] for n in (8, 2, 5, 1)]
    merged = paper_row(known["doi"])["id"]
    assert [paper_id for paper_id, _ in listed() if paper_id != merged] == numbers and (merged, ["Ada"]) in listed() and len(listed()) == 5
    assert dict(listed())[numbers[1]] == ["Ada", "Bob"] and rows("SELECT count(*) FROM papers WHERE doi=?", known["doi"])[0][0] == 1
    second = rows("SELECT * FROM papers WHERE id=?", numbers[1])[0]
    assert second["abstract"] == "The words of 2 are in order" and json.loads(second["authors"]) == ["Bob", "Ada"] and second["pmid"] == "50000002"
    assert paper_row("10.7777/w8")["feed_date"] == str(date.today())       # dated ahead

    client = app.test_client()
    page = client.get(f"/tab/{tab}?days=90").data.decode()
    assert page.count('class="score"') == 0 and "Update to collect" not in page and 'class="authors">Bob, Ada<' in page and re.findall('class="by"[^>]*>(\\w+)<', page.split(f'data-paper="{numbers[1]}"')[1].split("</li>")[0]) == ["Ada", "Bob"]
    other = values["tabs"][0]["id"]
    assert scores()[numbers[1], other] is not None and (numbers[1], tab) not in scores()        # ranked in the topic tabs too
    assert client.post("/rate", json={"paper": numbers[1], "tab": tab, "rating": 1}).status_code == 400
    assert 'id="split"' in page and 'class="split single"' in page and 'class="round pick"' not in page.split('id="view"')[1].split("</section>")[0]
    client.post("/skip", json={"paper": numbers[1], "tab": tab, "skipped": True})
    before = scores()
    client.post("/rerank")
    assert scores() == before and numbers[1] not in [paper_id for paper_id, _ in listed()]
    page = client.get(f"/tab/{tab}?days=90").data.decode()                # kept at the bottom
    listing, skipped = page.split('id="view"')[1].split("</section>")[0].split('<details class="below skipped">')
    assert "1 seen" in skipped and "Put it back" in skipped and f'data-paper="{numbers[1]}"' in skipped and f'data-paper="{numbers[1]}"' not in listing
    assert "5 found" in page and "scanned</h2>" not in page and "scanned</h2>" in client.get(f"/tab/{other}?days=90").data.decode()
    assert client.post("/rate", json={"paper": numbers[1], "tab": tab, "rating": 0}).json["ok"] and numbers[1] in [paper_id for paper_id, _ in listed()]     # undone
    client.post("/skip", json={"paper": numbers[1], "tab": tab, "skipped": True})
    places = client.get(f"/paper/{numbers[0]}").data.decode()
    assert "By Ada" in places and "By " not in client.get(f"/paper/{rows('SELECT id FROM papers ORDER BY id LIMIT 1')[0][0]}").data.decode()
    assert [each["id"] for each in paper_map.build(values)["tabs"]] == [each["id"] for each in values["tabs"][:2]]
    assert "error" not in seek.diagnose("10.7777/w1", values) and client.get("/ratings").status_code == 200
    # One that OpenAlex lists late is new today, and nothing is fetched twice
    services.works.append(written(9, [ADA], 12))
    ingest.run_update()
    assert paper_row("10.7777/w9")["feed_date"] == str(date.today()) and len(listed()) == 5
    # Without the tab, papers from journals you do not follow leave
    values["tabs"] = values["tabs"][:2]
    settings_file.save(values)
    with db.connect() as conn:
        ingest.recheck(conn, values)
    assert paper_row("10.7777/w1")["status"] == "dropped" and paper_row(known["doi"])["status"] == "feed"


def test_an_app_with_only_author_tabs_works(services, settings):
    values = {**settings_file.load(), "tabs": [], "journals": [], "categories": []}
    settings_file.save(values)
    tab = follow(values, (ADA, "Ada"))
    services.works = [written(1, [ADA], 2)]
    ingest.run_update()
    client = app.test_client()
    assert "Work number 1" in client.get(f"/tab/{tab}").data.decode()
    assert all(client.get(path).status_code == 200 for path in ("/map", "/map/data", "/map/space", "/ratings", "/settings", "/saved", "/counts"))


def test_author_tabs_are_saved_from_settings(services, settings):
    client, first = app.test_client(), settings["tabs"][0]
    people = [{"id": ADA, "name": "Ada B. Example"}]
    client.post("/settings", data={"tab_id": [first["id"], ""], "tab_name": ["Project", "People"], "tab_description": ["x", ""], "tab_required": ["", ""],
                                   "tab_excluded": ["", ""], "tab_cutoff": ["", ""], "tab_authors": ["", json.dumps(people)], "tab_color": ["", ""], "category": settings["categories"]})
    tabs = settings_file.load()["tabs"]
    assert [tab["authors"] for tab in tabs] == [None, people] and "Ada B. Example" in client.get("/settings").data.decode()


# ---------- counts, sides and marks ----------

def test_badge_counts_more_than_the_page_lists(services, settings, monkeypatch):
    monkeypatch.setattr(ranking, "SHOW_AT_MOST", 3)
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    settings_file.save({**settings_file.load(), "cutoff": 20, "wildcards": 0})
    tab, client = settings["tabs"][0]["id"], app.test_client()
    values = settings_file.load()
    with db.connect() as conn:
        view = ranking.tab_view(ranking.feed_papers(conn, values, 90), values, tab)
    page = client.get(f"/tab/{tab}?days=90").data.decode()
    assert view["above"] > 3 == view["shown"] and client.get("/counts?days=90").json[tab] == view["above"]
    top, below = page.split('class="papers above"')[1].split('<details class="below"')
    assert top.count('class="score"') == 3 and f"The best 3 of {view['above']}" in top and f"{len(view['papers']) - view['above']} below cutoff" in below
    assert f'data-paper="{view["papers"][3]["id"]}"' not in page.split('id="side"')[0]          # above the cutoff, so not called below it
    total = rows("SELECT count(*) FROM papers WHERE status != 'imported'")[0][0]
    with db.connect() as conn:
        looked_at = [paper for paper in ranking.feed_papers(conn, values, 90) if tab in paper["scores"]]
    assert f">{len(looked_at):,} scanned<" in page and f"{total:,} scanned in total" in page and "To rate" not in page and client.get("/status").json["scanned"] == total
    settings_file.save({**values, "tabs": [{**values["tabs"][0], "excluded_terms": ["centriole"]}, values["tabs"][1]]})
    client.post("/rerank")
    fewer = int(re.search(r">([\d,]+) scanned<", client.get(f"/tab/{tab}?days=90").data.decode())[1].replace(",", ""))
    assert 0 < fewer < len(looked_at)


def test_rejects_have_a_side_and_cards_say_where_they_were_rated(services, settings):
    ingest.run_update()
    teach(services, settings, "centriole", 0)
    teach(services, settings, "neural", 1)
    ranking.rank_if_stale()
    first, second = (tab["id"] for tab in settings["tabs"])
    client, paper = app.test_client(), rows("SELECT id FROM papers WHERE status='feed' AND id NOT IN (SELECT paper_id FROM ratings) ORDER BY feed_date DESC")[0]["id"]
    client.post("/rate", json={"paper": paper, "tab": first, "rating": -1})
    side = lambda **query: client.get(f"/tab/{first}", query_string={"days": 90, **query}).data.decode().split('id="side"')[1]
    assert f'data-paper="{paper}"' in side(side="rejects") and f'data-paper="{paper}"' not in side()
    assert 'Picks <span class="number">8</span>' in side(side="rejects") and 'Rejects <span class="number">1</span>' in side()
    assert 'title="Rejected in Project"' in side(side="rejects") and side().count('title="Picked in Project"') == 8
    view = client.get(f"/tab/{second}?days=90&more=2000").data.decode().split('id="side"')[0]
    assert 'title="Rejected in Project"' in view.split(f'data-paper="{paper}"')[1].split("</p>")[0]         # still to rate in the other tab
    client.post("/save", json={"paper": paper, "saved": True})
    assert 'title="Rejected in Project"' in client.get("/saved").data.decode()


def test_left_out_papers_say_why(services, settings):
    ingest.run_update()
    with db.connect() as conn:
        conn.execute("UPDATE papers SET status='dropped', drop_reason='type: Editorial' WHERE id=1")
    assert "type: Editorial" in app.test_client().get("/settings").data.decode()


# ---------- settings that save themselves, and Saved by tab ----------

def settings_form(**changes):
    """What the Settings page sends."""
    values = settings_file.load()
    tabs = values["tabs"]
    return {**{name: values[name] for name in ("cutoff", "wildcards", "look_back_days", "email", "ncbi_key", "openalex_key", "model")},
            "pubmed_queries": "\n".join(values["pubmed_queries"]), "category": values["categories"], "tab_id": [t["id"] for t in tabs], "tab_name": [t["name"] for t in tabs],
            "tab_color": [t["color"] for t in tabs], "tab_description": [t["description"] for t in tabs], "tab_required": ["\n".join(t["required_terms"]) for t in tabs],
            "tab_excluded": ["\n".join(t["excluded_terms"]) for t in tabs], "tab_cutoff": [t["cutoff"] or "" for t in tabs],
            "tab_authors": [json.dumps(t["authors"]) if t["authors"] is not None else "" for t in tabs], **changes}


def test_saving_the_settings_page_as_it_is_changes_nothing(services, settings):
    follow(settings, (ADA, "Ada"))
    before = settings_file.load()
    version = re.search('name="version" value="([0-9a-f]+)"', app.test_client().get("/settings").data.decode())[1]
    answer = app.test_client().post("/settings", data=settings_form(version=version)).json
    assert settings_file.load() == before and answer["version"] == version and not answer["fetch"]


def test_saving_says_what_is_needed_next(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    save = lambda **changes: (lambda answer: (answer["stale"], answer["fetch"]))(app.test_client().post("/settings", data=settings_form(**changes)).json)
    assert save(email="a@b.c", cutoff=61, tab_name=["Renamed", "Methods"]) == (False, False)
    assert save(category=settings["categories"][:1]) == (True, False)
    app.test_client().post("/rerank")
    assert save(category=settings["categories"])[1] and save(look_back_days=20)[1] and save(pubmed_queries="efflux")[1]
    app.test_client().post("/rerank")
    assert save(tab_description=["centrioles", ""]) == (True, False)


def test_a_removed_tab_comes_back_with_its_ratings(services, settings):
    teach(services, settings, "centriole", 0)
    client, whole = app.test_client(), settings_form()
    before = settings_file.load()
    client.post("/settings", data={**whole, **{name: values[1:] for name, values in whole.items() if name.startswith("tab_")}})
    assert len(settings_file.load()["tabs"]) == 1
    client.post("/settings", data=whole)
    assert settings_file.load() == before and len(rows("SELECT * FROM ratings WHERE tab_id=?", before["tabs"][0]["id"])) == 8


def test_half_done_tabs_are_not_lost_or_doubled(services, settings):
    client, whole = app.test_client(), settings_form()
    client.post("/settings", data={**whole, "tab_name": ["", "Methods"]})                 # emptied on the way to a new name
    assert [tab["name"] for tab in settings_file.load()["tabs"]] == ["Project", "Methods"]
    more = lambda name: {**{key: [*values, {"tab_id": "0a1b2c3d", "tab_name": name}.get(key, "")] for key, values in whole.items() if key.startswith("tab_")}}
    client.post("/settings", data={**whole, **more("")})
    assert len(settings_file.load()["tabs"]) == 2
    for _ in range(2):
        client.post("/settings", data={**whole, **more("Third")})
    assert [tab["id"] for tab in settings_file.load()["tabs"]][2:] == ["0a1b2c3d"]


def test_an_old_settings_page_does_not_overwrite(services, settings):
    client = app.test_client()
    old = re.search('name="version" value="([0-9a-f]+)"', client.get("/settings").data.decode())[1]
    form = settings_form(version=old)
    client.post("/cutoff", json={"tab": settings["tabs"][0]["id"], "cutoff": 77})
    assert client.post("/settings", data=form).status_code == 409 and settings_file.load()["tabs"][0]["cutoff"] == 77
    client.post("/journals", json={"remove": settings["journals"][0]["issns"][0]})          # saved one by one, from that page itself
    now = re.search('name="version" value="([0-9a-f]+)"', client.get("/settings").data.decode())[1]
    client.post("/journals", json={"add": [settings["journals"][0]]})
    assert client.post("/settings", data=settings_form(version=now)).status_code == 200


def test_saved_papers_are_grouped_by_the_tabs_they_were_picked_in(services, settings):
    ingest.run_update()
    client, (first, second) = app.test_client(), (tab["id"] for tab in settings["tabs"])
    both, one, none = (row["id"] for row in rows("SELECT id FROM papers WHERE status='feed' ORDER BY id LIMIT 3"))
    for paper in (both, one, none):
        client.post("/save", json={"paper": paper, "saved": True})
    for paper, tab, rating in ((both, first, 1), (both, second, 1), (one, second, 1), (one, first, -1), (none, first, -1)):
        client.post("/rate", json={"paper": paper, "tab": tab, "rating": rating})
    parts = client.get("/saved").data.decode().split('class="group"')[1:]
    listed = [(re.search("(Project|Methods|No assignment)", part)[0], {int(i) for i in re.findall(r'class="paper" data-paper="(\d+)"', part)}) for part in parts]
    assert listed == [("Project", {both}), ("Methods", {both, one}), ("No assignment", {none})]


def test_author_tabs_come_after_the_others(services, settings):
    people, (first, second) = follow(settings, (ADA, "Ada")), (tab["id"] for tab in settings["tabs"])
    client = app.test_client()
    client.post("/tabs/order", json={"tabs": [people, second, first]})
    assert [tab["id"] for tab in settings_file.load()["tabs"]] == [second, first, people]
    form = settings_form(tab_id=[people, second, first], tab_name=["People", "Methods", "Project"], tab_authors=["[]", "", ""])
    answer = client.post("/settings", data=form).json
    assert [tab["id"] for tab in settings_file.load()["tabs"]] == [second, first, people]
    assert client.post("/settings", data=settings_form(version=answer["version"])).status_code == 200
    services.works = [written(1, [ADA], 3), written(2, [ADA], 4)]
    settings_file.save({**settings_file.load(), "tabs": [*settings_file.load()["tabs"][:2], {**settings_file.load()["tabs"][2], "authors": [{"id": ADA, "name": "Ada"}]}]})
    ingest.run_update()
    assert ">2 found<" in client.get(f"/tab/{people}?days=14").data.decode()


def test_a_paper_with_hundreds_of_authors_does_not_hide_the_others(services, settings):
    crowd = [f"A6{n:09d}" for n in range(150)]
    services.works = [written(1, [ADA], 3), written(2, [*crowd, ADA], 4), written(3, [*crowd, "A5000000009"], 5), written(4, [BOB], 5, type="conference-paper")]
    tab = follow(settings, (ADA, "Ada"), (BOB, "Bob"))
    services.stray = {3}                    # listed although nobody you follow wrote it
    ingest.run_update()
    assert {(row[0], row[1]) for row in rows("SELECT author_id, title FROM written_by JOIN papers ON id=paper_id")} == {
        (ADA, services.works[0]["title"]), (ADA, services.works[1]["title"]), (BOB, services.works[3]["title"])}
    assert len(json.loads(paper_row("10.7777/w2")["authors"])) == 151
    assert not rows("SELECT * FROM fetches WHERE source='authors' AND error != ''")


def test_entries_with_one_orcid_are_followed_together(services, settings):
    other = "A5000000008"
    services.people = [(ADA, "Nate Example", "0000-0001-0000-0001"), (other, "Nathaniel J. Example", "0000-0001-0000-0001"), (BOB, "Bob", None)]
    services.works = [written(1, [other], 3), written(2, [BOB], 4)]
    follow(settings, (ADA, "Nate"), (BOB, "Bob"))
    ingest.run_update()
    assert {tuple(row) for row in rows("SELECT author_id, doi FROM written_by JOIN papers ON id=paper_id")} == {(ADA, "10.7777/w1"), (BOB, "10.7777/w2")}


def test_an_author_tab_says_that_collecting_failed(services, settings):
    tab, client = follow(settings, (ADA, "Ada")), app.test_client()
    services.down.add("api.openalex.org")
    ingest.run_update()
    assert "The last attempt to collect papers by Ada failed" in client.get(f"/tab/{tab}").data.decode()
    services.down.clear()
    services.works = [written(1, [ADA], 3)]
    ingest.run_update()
    assert "failed" not in client.get(f"/tab/{tab}").data.decode().split('id="view"')[1]


# ---------- the bar about failing sources ----------

def test_the_problem_bar_clears_and_can_be_closed(services, settings):
    client = app.test_client()
    bar = lambda: re.search('class="warning"[^>]*data-key="([^"]*)"><span>(.*?)</span>', client.get("/saved").data.decode())
    follow(settings, (ADA, "Ada"))
    ingest.run_update()
    assert bar() is None
    services.down.add("api.openalex.org")
    ingest.run_update()
    assert bar()[2] == "Failed to load papers from the authors you follow. The next update tries again."
    key = bar()[1]
    client.post("/problem/close", json={"key": key})
    assert bar() is None and "Problem" in client.get("/settings").data.decode()        # still told there
    ingest.run_update()
    assert bar() and bar()[1] != key                                                    # failed again, so said again
    services.down.clear()
    ingest.run_update()
    assert bar() is None and "Problem" not in client.get("/settings").data.decode()     # worked, a moment later


def test_a_problem_from_before_the_update_mark_clears_too(services, settings):
    with db.connect() as conn:
        for error in ("SourceError: no", "SourceError: no", ""):
            conn.execute("INSERT INTO fetches (at, source, start, end, found, added, without_abstract, error) VALUES ('2026-12-30T15:23:59', 'authors', '2026-09-01', '2026-12-30', 3, 3, 0, ?)", (error,))
        assert not [entry for entry in ingest.health(conn) if entry["warning"]]


# ---------- updating quickly ----------

def asked(services, part=""):
    """The requests made since the last call"""
    calls, services.calls = [url for url in services.calls if part in url], []
    return calls


def preprint_like(services, number, day=0, category="cell biology"):
    return {**services.paper("centriole", preprint=True), "doi": f"10.64898/2026.02.02.{number:06d}", "pmid": str(41000000 + number), "category": category,
            "title": f"A late preprint about centrioles, number {number}", "day": date.today() - timedelta(days=day)}


def test_what_was_just_asked_is_not_asked_again(services, settings, monkeypatch):
    monkeypatch.setattr(ingest, "RECENT", 2)
    services.down.add("api.crossref.org")
    assert ingest.run_update() > 0
    last, _ = rows("SELECT value FROM meta WHERE key='last_update'"), asked(services)
    services.down.clear()
    ingest.run_update()
    assert {url.split("/")[2] for url in asked(services)} <= {"api.crossref.org", "api.openalex.org", "api.biorxiv.org"}    # what failed is tried again
    assert last
    with db.connect() as conn:
        db.set_meta(conn, "last_update", "earlier")
    messages = []
    asked(services)
    monkeypatch.setattr(ingest, "RECENT_HOURS", {"links": 12})
    assert ingest.run_update(messages.append) == 0 and not asked(services) and "checked just now" in messages[-1]
    assert rows("SELECT value FROM meta WHERE key='last_update'")[0][0] == "earlier"          # nothing was looked up, so do not say so
    settings["categories"] = [*settings["categories"], "ecology"]                           # a new source is asked at once, and only that
    settings_file.save(settings)
    ingest.run_update()
    assert (calls := asked(services, "details")) and len(calls) < 6 and not asked(services, "eutils")
    with db.connect() as conn:          # "Refetch recent"
        conn.execute("UPDATE coverage SET end=min(end, ?)", (str(date.today() - timedelta(days=10)),))
    ingest.run_update()
    assert {"eutils.ncbi.nlm.nih.gov", "api.crossref.org", "api.biorxiv.org"} <= {url.split("/")[2] for url in asked(services)}
    with db.connect() as conn:
        conn.execute("UPDATE asked SET at=?", ((datetime.now() - timedelta(hours=3)).isoformat(timespec="seconds"),))
    ingest.run_update()
    assert asked(services, "eutils")


def test_pubmed_papers_already_here_are_not_fetched_again(services, settings):
    ingest.run_update()
    known, services.fetched = set(services.fetched), []
    new = {**services.paper("neural", in_pubmed=True), "doi": "10.5555/new", "pmid": "42000000", "title": "A new paper about circuits in the cortex", "day": date.today()}
    services.papers.append(new)
    ingest.run_update()
    assert known and services.fetched == ["42000000"] and paper_row("10.5555/new")["abstract"]
    found = [row["found"] for row in rows("SELECT * FROM fetches WHERE source='pubmed' ORDER BY id")]
    assert found[-1] > 1                    # the ones left out still count, or the source would seem to have gone quiet
    with db.connect() as conn:
        conn.execute("UPDATE coverage SET end=?", (str(date.today() - timedelta(days=10)),))
    services.fetched = []
    ingest.run_update()
    assert len(services.fetched) > 10       # "Refetch recent" gets them all


def test_only_what_was_added_to_a_days_list_is_read(services, settings, monkeypatch):
    monkeypatch.setattr(ingest, "DAILY_CATEGORIES", 2)
    ingest.run_update()                                     # by category, and looks up how long the lists are
    services.papers.append(preprint_like(services, 1))
    asked(services)
    ingest.run_update()
    assert len(asked(services, "details")) == ingest.OVERLAP_DAYS + 1 and paper_row("10.64898/2026.02.02.000001")["feed_date"] == str(date.today())
    late = [preprint_like(services, 2, day=2), preprint_like(services, 3, day=1, category="ecology")]
    services.papers += late
    ingest.run_update()
    assert len(asked(services, "details")) == ingest.OVERLAP_DAYS + 1
    assert paper_row(late[0]["doi"])["feed_date"] == str(date.today()) and not rows("SELECT 1 FROM papers WHERE doi=?", late[1]["doi"])     # not followed
    # If a list changed elsewhere than at its end, the whole day is read again
    services.papers.insert(0, preprint_like(services, 4, day=1))
    ingest.run_update()
    assert paper_row("10.64898/2026.02.02.000004")
    # A category followed since then has not read those lists
    settings["categories"] = CATEGORIES
    settings_file.save(settings)
    ingest.run_update()
    assert paper_row(late[1]["doi"])["status"] == "feed"
    asked(services)
    services.papers.append(preprint_like(services, 5, category="ecology"))
    ingest.run_update()
    assert len(asked(services, "details")) == ingest.OVERLAP_DAYS + 1 and paper_row("10.64898/2026.02.02.000005")


def test_both_ways_of_reading_biorxiv_give_the_same_papers(services, settings, monkeypatch):
    everything, found = services.papers, []
    for least in (2, 99):
        monkeypatch.setattr(ingest, "DAILY_CATEGORIES", least)
        with db.connect() as conn:
            for table in ("coverage", "read_to", "asked", "written_by", "citations", "checked", "vectors", "papers"):
                conn.execute(f"DELETE FROM {table}")
        services.papers = everything[30:]
        ingest.run_update()
        services.papers = everything[30:] + everything[:30]
        ingest.run_update()
        found.append({tuple(row) for row in rows("SELECT doi, title, abstract, category, status, seen_date FROM papers")})
    assert found[0] == found[1] and len(found[0]) > 50


def test_a_slow_source_does_not_hold_up_the_others(services, settings, monkeypatch):
    release, ranked, calm = threading.Event(), [], services.biorxiv
    monkeypatch.setattr(ingest, "RANK_AFTER", 0)
    monkeypatch.setattr(services, "biorxiv", lambda *args: (release.wait(10), calm(*args))[1])
    original = ranking.rank_if_stale

    def rank(progress=lambda message: None):
        original(progress)
        ranked.append({row["kind"] for row in rows("SELECT DISTINCT kind FROM papers")})
        release.set()
    monkeypatch.setattr(ranking, "rank_if_stale", rank)
    ingest.run_update()
    assert ranked == [{"journal"}, {"journal", "preprint"}]


def test_a_service_that_takes_a_minute_to_fail_is_left_for_later(monkeypatch):
    clock, count = [0.0], []
    monkeypatch.setattr(http.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(http.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(http, "next_call", {})

    def stall(*args, **kwargs):
        count.append(1)
        clock[0] += 70
        return Answer(504, "Gateway Timeout")
    monkeypatch.setattr(http.session, "request", stall)
    with pytest.raises(SourceError, match="504"):
        http.request("GET", "https://api.biorxiv.org/details")
    assert len(count) == 2


def test_stopping_an_update_leaves_no_false_alarm(services, settings):
    ingest.run_update()
    with db.connect() as conn:
        conn.execute("DELETE FROM checked")
        conn.execute("DELETE FROM citations")

    def stop(message):
        if "Reference lists" in message or "1 of" in message:
            raise ingest.Stop
    with pytest.raises(ingest.Stop):
        ingest.run_update(stop)
    assert not rows("SELECT * FROM fetches WHERE error != ''") and not ingest.update_lock.locked()


def test_an_opened_abstract_names_every_author(services, settings):
    ingest.run_update()
    names, client = ["Ada One", "Bea Two", "Cy Three", "Di <Four>"], app.test_client()
    tab = settings["tabs"][0]["id"]
    first, second = [paper_id for paper_id, in rows("SELECT id FROM papers WHERE status='feed' ORDER BY id LIMIT 2")]
    with db.connect() as conn:
        conn.execute("UPDATE papers SET authors=?, saved=1 WHERE id=?", (json.dumps(names), first))
        conn.execute("UPDATE papers SET authors='[]', saved=1 WHERE id=?", (second,))
    client.post("/rate", json={"paper": first, "tab": tab, "rating": 1})
    for address in ("/saved", f"/tab/{tab}", "/ratings"):
        assert '<p class="all-authors">Ada One, Bea Two, Cy Three, Di &lt;Four&gt;</p>' in client.get(address).data.decode(), address


def test_seek_says_when_a_doi_is_not_registered(services, settings):
    look = lambda doi: seek.diagnose(doi, settings)["error"]
    assert look("10.1038/s41564-026-02550-w").startswith("10.1038/s41564-026-02550-w isn't registered yet.")
    services.registered.add("10.5281/zenodo.1234567")               # another agency's, such as DataCite
    assert look("10.5281/zenodo.1234567").startswith("Neither PubMed, Crossref nor bioRxiv has a record")
    services.down.add("doi.org")
    assert look("10.1038/s41564-026-02550-w").startswith("Neither PubMed, Crossref nor bioRxiv has a record")


def test_seek_offers_the_abstract_and_the_paper(services, settings):
    ingest.run_update()
    paper = services.paper("neural", preprint=True, category=CATEGORIES[0])
    page = app.test_client().post("/seek", data={"reference": paper["doi"]}).data.decode()
    assert f'href="https://doi.org/{paper["doi"]}"' in page and "Open paper" in page
    assert '<button class="title" aria-expanded="false">' in page and paper["abstract"][:60] in page and '<p class="all-authors">' in page


def test_seek_suggests_papers_while_typing(services, settings):
    papers = {"a": ("Energy coupling in a transporter", ["Ana Müller", "Bo Li", "Cy O'Brien", "Di Sørensen"], "Nature", "2026-03-01"),
              "b": ("Müller cells of the retina", ["Ed Young"], "Cell", "2025-02"), "c": ("Lipids in cells", ["Flo Li-Mueller"], "Nature Methods", "2026")}
    with db.connect() as conn:
        ids = {key: ingest.store(conn, text.record(title=title, authors=authors, journal=journal, published=day, doi=f"10.5555/{key}", source="import"))[0]
               for key, (title, authors, journal, day) in papers.items()}
    client = app.test_client()
    page = lambda query: client.get("/seek/suggest", query_string={"q": query}).data.decode()
    found = lambda query: {key for key, paper_id in ids.items() if f'value="{paper_id}"' in page(query)}
    assert found("muller") == {"a", "b"} and found("ana muller") == found("sorens 2026") == found("o'brien") == {"a"}
    assert found("li nature") == {"a", "c"} and found("nature methods") == {"c"} and found("muller 2025") == {"b"}
    assert found("10.5555/b") == {"b"} and found("10.5555/none") == found("zebra") == found("%") == found("") == set()
    assert "Ana Müller, …, Cy O&#39;<mark>Brien</mark>, Di Sørensen" in page("brien")           # an author in the middle is shown too
    assert "<mark>&lt;" not in page("<script>") and "<script>" not in page("<script> energy")
    with db.connect() as conn:                                                                   # a new paper is found at once
        ids["d"] = ingest.store(conn, text.record(title="Zebra stripes", source="import"))[0]
    assert found("zeb") == {"d"}


def test_the_icon_is_served(services):
    client = app.test_client()
    page = client.get("/saved").data.decode()
    for address in ["/favicon.ico", *re.findall(r'<link rel="(?:icon|apple-touch-icon)"[^>]* href="([^"]+)"', page)]:
        assert client.get(address).mimetype.startswith("image/"), address


def test_seek_rates_in_each_tab(services, settings):
    teach(services, settings, "centriole", 0)
    ingest.run_update()
    client, (first, second) = app.test_client(), [tab["id"] for tab in settings["tabs"]]
    paper_id = paper_row(services.paper("neural", preprint=True, category=CATEGORIES[0])["doi"])["id"]

    def pressed():
        """{tab id: the button pressed on the Seek page}"""
        page = client.post("/seek", data={"reference": "", "paper": paper_id}).data.decode()
        assert f'class="tab-scores" data-paper="{paper_id}"' in page
        groups = page.split('<span class="rating" data-tab="')[1:]
        return {group.split('"')[0]: re.findall(r'data-rating="([^"]+)" aria-pressed="true"', group.split("</span>")[0]) for group in groups}

    assert pressed() == {first: [], second: []}
    client.post("/rate", json={"paper": paper_id, "tab": first, "rating": -1})
    client.post("/skip", json={"paper": paper_id, "tab": second, "skipped": True})
    assert pressed() == {first: ["-1"], second: ["skip"]}
