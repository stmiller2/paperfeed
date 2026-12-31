"""Cleaning and identifying papers. Shared by all sources."""
import hashlib
import html
import re
from functools import lru_cache

RECORD_FIELDS = {"doi": None, "pmid": None, "title": "", "abstract": "", "authors": [], "journal": "", "issns": [],
                 "category": "", "kind": "journal", "pubtypes": [], "published": "", "seen_date": "", "source": ""}


def record(**values):
    """The one format every source returns."""
    unknown = set(values) - set(RECORD_FIELDS)
    if unknown:
        raise TypeError(f"unknown record fields: {unknown}")
    paper = {**RECORD_FIELDS, "authors": [], "issns": [], "pubtypes": [], **values}
    paper["doi"] = clean_doi(paper["doi"])
    paper["pmid"] = paper["pmid"] or None
    paper["title"] = clean(paper["title"])
    paper["abstract"] = clean_abstract(paper["abstract"])
    paper["published"] = clean_date(paper["published"])
    return paper


def clean(value):
    value = html.unescape(html.unescape(value or ""))
    value = re.sub(r"</?[A-Za-z][^<>]*>", "", value)
    return re.sub(r"\s+", " ", value).strip()


def clean_abstract(value):
    value = re.sub(r"<(jats:)?title>\s*(abstract|summary)\s*</(jats:)?title>", " ", value or "", flags=re.I)
    value = re.sub(r"</(jats:)?(title|p|sec)>", " ", value)
    return re.sub(r"^(abstract|summary)[:.]?\s+(?=[A-Z])", "", clean(value), flags=re.I)


def clean_doi(value):
    """Accepts a bare DOI, a doi.org link or a publisher URL containing a DOI."""
    match = re.search(r"10\.\d{4,9}/[^\s\"'<>?#]+", value or "")
    if not match:
        return None
    doi = match.group(0).rstrip(".,;)").lower()
    if doi.startswith(("10.1101/", "10.64898/")):
        doi = re.sub(r"(v\d+)?(\.full|\.abstract)?(\.pdf|\.full-text)?$", "", doi)
        doi = re.sub(r"v\d+$", "", doi)
    return re.sub(r"/(full|abstract|pdf|epdf)$", "", doi)


def find_pmid(value):
    match = re.search(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d+)|^\s*(?:pmid:?\s*)?(\d{6,9})\s*$", value or "", flags=re.I)
    return (match.group(1) or match.group(2)) if match else None


MONTHS = {name: i for i, name in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}


def clean_date(value):
    """Any publication date as YYYY, YYYY-MM or YYYY-MM-DD, or "" without a year. These sort correctly as text."""
    value = value or ""
    match = re.match(r"\s*(\d{4})(?:[-/](\d{1,2}))?(?:[-/](\d{1,2}))?(?!\d)", value)
    if match:
        year, month, day = match[1], int(match[2] or 0), int(match[3] or 0)
    else:
        found = re.search(r"(?<!\d)(?:19|20)\d{2}(?!\d)", value)
        if not found:
            return ""
        year, day = found[0], 0
        name = re.search(r"[A-Za-z]{3}", value)
        number = re.match(r"\s*(\d{1,2})[-/]\d{4}\s*$", value)       # 05/2023; day/month order is ambiguous otherwise
        month = MONTHS.get(name[0].lower(), 0) if name else int(number[1]) if number else 0
    if not 1 <= month <= 12:
        return year
    return f"{year}-{month:02d}" + (f"-{day:02d}" if 1 <= day <= 31 else "")


def title_key(title):
    return re.sub(r"[^a-z0-9]+", "", title.lower())


def title_code(title):
    """A number that equal titles share, whatever their punctuation, or 0 for a title too short to identify a paper."""
    key = title_key(title)
    return int.from_bytes(hashlib.sha1(key.encode()).digest()[:8], "big", signed=True) if len(key) > 25 else 0


@lru_cache(maxsize=1000)
def term_pattern(term):
    """Whole-word, case-insensitive; a trailing * matches any ending."""
    stem = re.escape(term.strip().rstrip("*"))
    return re.compile(rf"(?<!\w){stem}" + ("" if term.strip().endswith("*") else r"(?!\w)"), re.I)


def has_term(term, body, lowered):
    """lowered: body in lower case. Looking for the letters first is many times faster than the pattern alone."""
    return term.strip().rstrip("*").lower() in lowered and bool(term_pattern(term).search(body))
