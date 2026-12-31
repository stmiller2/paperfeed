"""bioRxiv's own API. Docs: https://api.biorxiv.org/

Checked live in December 2026: 30 records per page for /details, 100 for /pubs, and /pubs uses the field
"preprint_doi" although the documentation says "biorxiv_doi". Page size is read from the response, not assumed.
"""
from paperfeed.sources.http import SourceError, get_json, together
from paperfeed.text import clean_doi, record

BASE = "https://api.biorxiv.org/"


def page(path, cursor, params=None):
    """(records from this position on, how many there are in all)"""
    data = get_json(BASE + path.format(cursor=cursor), params=params)
    try:
        message = data["messages"][0]
        rows = data.get("collection") or []
    except (KeyError, IndexError, TypeError) as error:
        raise SourceError(f"bioRxiv returned an unexpected format: {str(data)[:200]}") from error
    status = str(message.get("status", "")).lower()
    if not rows and cursor == 0 and status != "ok" and "no " not in status:
        raise SourceError(f"bioRxiv answered: {status}")
    return rows, int(message.get("total", 0))


def pages(path, params=None, start=0):
    """Every record from this position on. The first page tells how many follow, so those are fetched together."""
    rows, total = page(path, start, params)
    size = len(rows)
    if size and total > start + size:
        for more, _ in together(lambda cursor: page(path, cursor, params), range(start + size, total, size)):
            rows += more
        if start + len(rows) < total:
            raise SourceError(f"bioRxiv reported {total} records but gave {start + len(rows)}")
    return rows


def read(row):
    return record(
        doi=row["doi"], title=row["title"], abstract=row.get("abstract", ""),
        authors=[" ".join(reversed([part.strip() for part in name.split(",", 1)]))
                 for name in row.get("authors", "").split(";") if name.strip()],
        journal=row.get("server") or "bioRxiv", category=row.get("category", "").lower(), kind="preprint",
        published=row["date"], seen_date=row["date"], source="biorxiv")


def first_versions(rows):
    try:
        return [read(row) for row in rows if str(row["version"]) == "1"]
    except KeyError as error:
        raise SourceError(f"bioRxiv records no longer contain the field {error}") from error


def fetch(category, start, end):
    """First versions posted in one category. Revisions are skipped, or old papers would keep coming back."""
    path = f"details/biorxiv/{start}/{end}/{{cursor}}/json"
    rows = pages(path, params={"category": category.replace(" ", "_")})
    papers = first_versions(rows)
    matching = [paper for paper in papers if paper["category"] == category]
    if len(papers) >= 5 and len(matching) < len(papers) / 2:
        raise SourceError(f"bioRxiv ignored the category filter for '{category}'")
    return matching


DAY = "details/biorxiv/{day}/{day}/{{cursor}}/json"        # one day's list, of all categories


def name(row):
    return f"{row['doi']}v{row['version']}"


def fetch_day(day, records=0, last=""):
    """(first versions of all categories posted that day, how many records its list has, the name of the last one)

    records, last: what this gave the time before. A day's list only grows at its end, so then only what was added since is
    fetched. It starts at the last record read: if another one is in that place, the whole day is read again.
    """
    path = DAY.format(day=day)
    if records:
        rows = pages(path, start=records - 1)
        if rows and last in ("", name(rows[0])):
            return first_versions(rows[1:]), records - 1 + len(rows), name(rows[-1])
    rows = pages(path)
    return first_versions(rows), len(rows), name(rows[-1]) if rows else ""


def count_day(day):
    """How many records a day's list has."""
    return page(DAY.format(day=day), 0)[1]


def fetch_links(start, end):
    """Pairs of (preprint DOI, journal DOI) for preprints whose journal version appeared in the period."""
    pairs = []
    for row in pages(f"pubs/biorxiv/{start}/{end}/{{cursor}}"):
        preprint = clean_doi(row.get("preprint_doi") or row.get("biorxiv_doi"))
        published = clean_doi(row.get("published_doi"))
        if preprint and published:
            pairs.append((preprint, published))
    return pairs


def lookup(doi):
    data = get_json(BASE + f"details/biorxiv/{doi}/na/json", missing_ok=True)
    rows = (data or {}).get("collection") or []
    return read(rows[0]) if rows else None
