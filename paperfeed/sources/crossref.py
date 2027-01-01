"""Crossref, the DOI registry. Docs: https://api.crossref.org/swagger-ui/index.html

Used as a safety net for journal papers PubMed has not listed yet. Often has no abstract.
"""
from datetime import timedelta
from urllib.parse import quote

from paperfeed.sources.http import SourceError, get_json
from paperfeed.text import clean, record

BASE = "https://api.crossref.org/"
FIELDS = "DOI,title,author,container-title,created,published,abstract,ISSN,type"
PAGE = 500


def polite(settings):
    return {"mailto": settings["email"]} if settings["email"] else {}


def read(item):
    authors = [f"{a.get('given', '')} {a.get('family', '')}".strip() or a.get("name", "") for a in item.get("author", [])]
    parts = (item.get("published", {}).get("date-parts") or [[]])[0]
    return record(
        doi=item["DOI"], title=" ".join(item.get("title") or []), abstract=item.get("abstract", ""),
        authors=[clean(name) for name in authors if name], journal=clean(" ".join(item.get("container-title") or [])),
        issns=item.get("ISSN", []), published="-".join(f"{part:02d}" for part in parts if part),
        kind="preprint" if item.get("type") == "posted-content" else "journal",
        seen_date=item["created"]["date-time"][:10], source="crossref")


def fetch(journals, start, end, settings):
    """Articles whose DOI was registered in the period."""
    issns = [issn for journal in journals for issn in journal["issns"]]
    filters = [f"issn:{issn}" for issn in issns] + [f"from-created-date:{start}", f"until-created-date:{end}"]
    items, cursor = [], "*"
    while True:
        params = {"filter": ",".join(filters), "select": FIELDS, "rows": PAGE, "cursor": cursor, **polite(settings)}
        try:
            message = get_json(BASE + "works", params=params)["message"]
            batch, cursor = message["items"], message.get("next-cursor")
        except (KeyError, TypeError) as error:
            raise SourceError("Crossref returned an unexpected format") from error
        check_filters(batch, set(issns), start, end)
        items += batch
        if len(batch) < PAGE or not cursor:
            break
    return [read(item) for item in items if item.get("type") == "journal-article" and item.get("title")]


def check_filters(items, issns, start, end):
    """A safeguard: if the filters were ever ignored, stop rather than import every article Crossref has."""
    earliest, latest = str(start - timedelta(days=1)), str(end + timedelta(days=1))
    wrong = [item for item in items if not issns & set(item.get("ISSN", []))
             or not earliest <= item["created"]["date-time"][:10] <= latest]
    if len(wrong) > max(2, len(items) * 0.2):
        raise SourceError("Crossref ignored the journal or date filter, so its results were discarded")


def lookup(doi, settings):
    data = get_json(BASE + f"works/{doi}", params=polite(settings), missing_ok=True)
    return read(data["message"]) if data and data["message"].get("title") else None


def is_registered(doi):
    """Whether doi.org knows a DOI, of any registration agency. New papers can be online for days before it does."""
    return get_json(f"https://doi.org/api/handles/{quote(doi, safe='/')}", missing_ok=True, tries=2) is not None


def find_journals(query, settings):
    data = get_json(BASE + "journals", params={"query": query, "rows": 40, **polite(settings)})
    found = [{"name": clean(item["title"]), "issns": item["ISSN"], "publisher": clean(item.get("publisher", ""))}
             for item in data["message"]["items"] if item.get("ISSN")]
    wanted = query.lower().strip()
    return sorted(found, key=lambda j: (j["name"].lower() != wanted, not j["name"].lower().startswith(wanted), len(j["name"])))[:12]
