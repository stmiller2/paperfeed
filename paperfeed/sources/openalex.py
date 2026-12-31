"""OpenAlex: reference lists, and the papers of authors you follow. Docs: https://docs.openalex.org

Chosen over Crossref because it also has references for many bioRxiv preprints that Crossref lists without any.
Worked without a key in December 2026, although OpenAlex has announced that keys will be required.
If it stops working, ranking carries on from the text alone.

Authors: it gives each person one ID, whatever way their name is written, so people who share a name stay apart. On a
check in December 2026 a preprint was listed under its author one day after bioRxiv posted it.
"""
import re

from paperfeed.sources.http import SourceError, get_json
from paperfeed.text import clean_doi, find_pmid, record

BASE = "https://api.openalex.org/works"
BATCH = 50
FIELDS = "id,doi,referenced_works"


def short_id(url):
    return url.rsplit("/", 1)[-1]


def read(work):
    """A paper's references plus itself, so that citing one of your picks also counts as a link to it."""
    return {short_id(url) for url in [work["id"], *(work.get("referenced_works") or [])]}


def options(settings):
    return {"api_key": settings["openalex_key"]} if settings["openalex_key"] else {}


def references(dois, settings):
    """{doi: set of OpenAlex IDs} for up to BATCH DOIs. Papers OpenAlex does not know are left out."""
    askable = [doi for doi in dois if not set(doi) & set("|,")]      # these characters separate filter values
    if not askable:
        return {}
    params = {"filter": "doi:" + "|".join(askable), "select": FIELDS, "per-page": BATCH, **options(settings)}
    data = get_json(BASE, params=params)
    try:
        works, count = data["results"], data["meta"]["count"]
        if count > len(askable) * 2:
            raise SourceError("OpenAlex ignored the DOI filter, so its results were discarded")
        found = {clean_doi(work["doi"]): read(work) for work in works if work.get("doi")}
    except (KeyError, TypeError) as error:
        raise SourceError(f"OpenAlex returned an unexpected format: {str(data)[:200]}") from error
    return {doi: found[doi] for doi in askable if doi in found}


def lookup(doi, settings):
    """One paper. Unlike references(), this follows a preprint that OpenAlex has merged with its journal version."""
    work = get_json(f"{BASE}/https://doi.org/{doi}", params={"select": FIELDS, **options(settings)}, missing_ok=True)
    return read(work) if work else None


# ---------- authors ----------

AUTHORS = "https://api.openalex.org/authors"
AUTHORS_AT_ONCE = 50
PAPERS = {"article", "preprint", "review", "letter", "editorial", "book-chapter", "conference-paper"}       # not datasets, corrections or peer reviews
PAPER_FIELDS = "id,ids,doi,title,publication_date,type,primary_location,authorships,abstract_inverted_index"


def find_authors(query, settings):
    """People by this name, or the one with this ORCID or OpenAlex ID: [{"id", "name", "about"}], the best match first."""
    orcid, known = re.search(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]", query, re.I), re.search(r"\bA\d{6,}\b", query, re.I)
    which = {"filter": f"orcid:{orcid[0]}"} if orcid else {"filter": f"ids.openalex:{known[0]}"} if known else {"search": query}
    data = get_json(AUTHORS, params={**which, "per-page": 8, "select": "id,display_name,works_count,last_known_institutions,topics", **options(settings)})
    try:
        return [{"id": short_id(row["id"]), "name": row["display_name"], "about": ", ".join(
            [place["display_name"] for place in (row["last_known_institutions"] or [])[:2]] + [f"{row['works_count']:,} works"]
            + [topic["display_name"] for topic in (row["topics"] or [])[:1]])} for row in data["results"]]
    except (KeyError, TypeError) as error:
        raise SourceError(f"OpenAlex returned an unexpected format: {str(data)[:200]}") from error


def abstract_of(work):
    """OpenAlex gives an abstract as {word: its positions}."""
    placed = [(at, word) for word, positions in (work.get("abstract_inverted_index") or {}).items() for at in positions]
    return " ".join(word for _, word in sorted(placed))


def same_people(author_ids, settings):
    """{OpenAlex ID: the ids among author_ids that mean the same person}. OpenAlex can have several entries for someone, with
    recent papers under any of them. Those with the same ORCID are taken together."""
    people = {author_id: {author_id} for author_id in author_ids}
    ask = lambda which: get_json(AUTHORS, params={"filter": which, "select": "id,orcid", "per-page": 200, **options(settings)})["results"]
    try:
        orcids = {}
        for row in ask("ids.openalex:" + "|".join(author_ids)):
            if row["orcid"]:
                orcids.setdefault(short_id(row["orcid"]), set()).add(short_id(row["id"]))
        for row in ask("orcid:" + "|".join(orcids)) if orcids else []:
            people.setdefault(short_id(row["id"]), set()).update(orcids.get(short_id(row["orcid"] or ""), ()))
    except (SourceError, KeyError, TypeError):
        pass                            # the entries chosen are still followed
    return people


def papers_by(author_ids, start, today, settings):
    """Everything these people published since `start`, as records with "by", the ids among author_ids that wrote it."""
    found, cursor, listed, people = [], "*", 0, same_people(author_ids, settings)
    while cursor:
        data = get_json(BASE, params={"filter": f"authorships.author.id:{'|'.join(people)},from_publication_date:{start}",
                                      "select": PAPER_FIELDS, "per-page": 200, "cursor": cursor, **options(settings)})
        try:
            if data["meta"]["count"] > 200 and len(author_ids) > 1:         # without a key, OpenAlex gives the first page only
                half = len(author_ids) // 2
                return papers_by(author_ids[:half], start, today, settings) + papers_by(author_ids[half:], start, today, settings)
            for work in data["results"]:
                listed += 1
                if work["type"] not in PAPERS:
                    continue
                authors = work["authorships"]
                if len(authors) >= 100:         # a list has only the first 100 authors of a paper, the paper by itself has all
                    authors = (get_json(f"{BASE}/{short_id(work['id'])}", params={"select": "id,authorships", **options(settings)}, missing_ok=True)
                               or work)["authorships"]
                by = set().union(*(people.get(short_id(each["author"].get("id") or ""), ()) for each in authors))
                if not by:
                    continue
                place = work["primary_location"] or {}
                source = place.get("source") or {}
                found.append({**record(
                    doi=work["doi"], pmid=find_pmid((work.get("ids") or {}).get("pmid")), title=work["title"], abstract=abstract_of(work),
                    authors=[each.get("raw_author_name") or each["author"]["display_name"] for each in authors],
                    journal=place.get("raw_source_name") or source.get("display_name") or "", issns=source.get("issn") or [],
                    kind="preprint" if work["type"] == "preprint" else "journal", published=work["publication_date"],
                    seen_date=min(work["publication_date"], str(today)), source="authors"), "by": sorted(by)})     # some are dated ahead
            cursor = data["meta"].get("next_cursor") if data["results"] else None
        except (KeyError, TypeError) as error:
            raise SourceError(f"OpenAlex returned an unexpected format: {str(data)[:200]}") from error
    if listed >= 20 and not found:
        raise SourceError("OpenAlex returned papers, but none by the authors asked for")
    return found
