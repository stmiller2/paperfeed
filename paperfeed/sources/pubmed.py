"""PubMed through NCBI E-utilities. Docs: https://www.ncbi.nlm.nih.gov/books/NBK25499/

Searches by Entrez date (when the record entered PubMed), not publication date, so late records are still caught.
"""
import xml.etree.ElementTree as ET
from datetime import date, timedelta

from paperfeed.sources.http import SourceError, request, together
from paperfeed.text import record

BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
PAGE = 200
SEARCH_LIMIT = 9999      # PubMed will not page past 10,000 results
MONTHS = {name: f"{i:02d}" for i, name in enumerate(
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), start=1)}


def identify(settings):
    values = {"tool": "paperfeed", "email": settings["email"], "api_key": settings["ncbi_key"]}
    return {key: value for key, value in values.items() if value}


def journal_term(journals):
    return " OR ".join(f'"{issn}"[ta]' for journal in journals for issn in journal["issns"])


def search(term, settings, start=None, end=None):
    """(how many records match, their PMIDs)"""
    data = {"db": "pubmed", "term": term, "retmode": "json", "retmax": SEARCH_LIMIT, **identify(settings)}
    if start:
        data |= {"datetype": "edat", "mindate": start.strftime("%Y/%m/%d"), "maxdate": end.strftime("%Y/%m/%d")}
    response = request("POST", BASE + "esearch.fcgi", data=data)
    try:
        result = response.json()["esearchresult"]
        if "ERROR" in result:
            raise SourceError(f"PubMed rejected the search: {result['ERROR']}")
        return int(result["count"]), result["idlist"]
    except (ValueError, KeyError) as error:
        raise SourceError(f"PubMed search returned an unexpected format: {response.text[:200]}") from error


def fetch(term, start, end, settings, known=lambda pmids: set()):
    """(records matching term that entered PubMed between two dates, inclusive, how many more were left out as known)

    known: a function that tells which of these PMIDs need not be fetched.
    """
    count, pmids = search(term, settings, start, end)
    if count > SEARCH_LIMIT:
        if start == end:
            raise SourceError(f"A PubMed search matched {count} papers in one day; make it narrower: {term[:80]}")
        middle = start + (end - start) // 2
        halves = fetch(term, start, middle, settings, known), fetch(term, middle + timedelta(days=1), end, settings, known)
        return halves[0][0] + halves[1][0], halves[0][1] + halves[1][1]
    if len(pmids) < count:
        raise SourceError(f"PubMed reported {count} papers but listed {len(pmids)}")
    skipped = known(pmids)
    wanted = [pmid for pmid in pmids if pmid not in skipped]

    def page(offset):
        data = {"db": "pubmed", "id": ",".join(wanted[offset:offset + PAGE]), "retmode": "xml", **identify(settings)}
        return parse(request("POST", BASE + "efetch.fcgi", data=data).content)

    papers = [paper for batch in together(page, range(0, len(wanted), PAGE)) for paper in batch]
    if len(wanted) >= 10 and len(papers) < len(wanted) * 0.8:
        raise SourceError(f"PubMed was asked for {len(wanted)} papers but only {len(papers)} could be read")
    return papers, count - len(wanted)


def lookup(settings, doi=None, pmid=None):
    if doi:
        # PubMed can fall back to a loose text match, so confirm the DOI afterwards.
        pmids = search(f'"{doi}"[aid]', settings)[1]
        if not pmids:
            return None
        data = {"id": ",".join(pmids[:5])}
    else:
        data = {"id": pmid}
    content = request("POST", BASE + "efetch.fcgi",
                      data={"db": "pubmed", "retmode": "xml", **data, **identify(settings)}).content
    for paper in parse(content):
        if (doi and paper["doi"] == doi) or (pmid and paper["pmid"] == pmid):
            return paper
    return None


def text_of(node):
    return "".join(node.itertext()) if node is not None else ""


def read_date(node):
    """A PubMed date element as YYYY, YYYY-MM or YYYY-MM-DD."""
    if node is None:
        return ""
    year, month, day = (node.findtext(part, "") for part in ("Year", "Month", "Day"))
    if not year:
        return node.findtext("MedlineDate", "")[:4]
    month = MONTHS.get(month[:3], month.zfill(2) if month.isdigit() else "")
    return "-".join(part for part in (year, month, day.zfill(2) if day and month else "") if part)


def parse(content):
    try:
        root = ET.fromstring(content)
    except ET.ParseError as error:
        raise SourceError(f"PubMed returned unreadable XML: {content[:200]!r}") from error
    papers = []
    for entry in root.findall("PubmedArticle"):
        article = entry.find("MedlineCitation/Article")
        if article is None:
            continue
        sections = []
        for part in article.findall("Abstract/AbstractText"):
            label = part.get("Label")
            sections.append(f"{label.capitalize()}: {text_of(part)}" if label else text_of(part))
        authors = []
        for author in article.findall("AuthorList/Author"):
            name = f"{author.findtext('ForeName') or author.findtext('Initials') or ''} {author.findtext('LastName') or ''}"
            authors.append(name.strip() or author.findtext("CollectiveName", ""))
        dois = [node.text for node in entry.findall("PubmedData/ArticleIdList/ArticleId") if node.get("IdType") == "doi"]
        dois += [node.text for node in article.findall("ELocationID") if node.get("EIdType") == "doi"]
        issns = {article.findtext("Journal/ISSN"), entry.findtext("MedlineCitation/MedlineJournalInfo/ISSNLinking")}
        history = {node.get("PubStatus"): read_date(node) for node in entry.findall("PubmedData/History/PubMedPubDate")}
        published = read_date(article.find("ArticleDate")) or read_date(article.find("Journal/JournalIssue/PubDate"))
        types = [text_of(node) for node in article.findall("PublicationTypeList/PublicationType")]
        papers.append(record(
            doi=dois[0] if dois else None,
            pmid=entry.findtext("MedlineCitation/PMID"),
            title=text_of(article.find("ArticleTitle")).removesuffix("."),
            abstract=" ".join(sections),
            authors=[name for name in authors if name],
            journal=article.findtext("Journal/Title", ""),
            issns=sorted(issn for issn in issns if issn),
            kind="preprint" if "Preprint" in types else "journal",
            pubtypes=types,
            published=published,
            seen_date=history.get("entrez") or history.get("pubmed") or date.today().isoformat(),
            source="pubmed",
        ))
    return papers
