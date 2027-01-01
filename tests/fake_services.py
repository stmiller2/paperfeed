"""Stand-ins for PubMed, bioRxiv, Crossref and OpenAlex that answer in the real services' formats, with invented papers.

bioRxiv, Crossref and OpenAlex shapes were copied from live responses in December 2026. The PubMed shape follows NCBI's
documentation.
"""
import json
import random
import re
from datetime import date, timedelta
from xml.sax.saxutils import escape

TOPICS = {
    "centriole": "centriole duplication centrosome PLK4 cilium spindle microtubule nucleation procentriole cartwheel",
    "chromatin": "chromatin nucleosome histone methylation enhancer transcription polycomb remodeler accessibility",
    "imaging": "microscopy segmentation deep-learning super-resolution cryo-electron tomography denoising image-analysis software",
    "ecology": "species biodiversity climate forest population migration habitat predator community coexistence",
    "immunity": "T-cell antigen cytokine infection antibody macrophage inflammation interferon vaccine tolerance",
    "neural": "cortex neuron synapse behaviour memory hippocampus circuit dopamine spike oscillation",
}
JOURNALS = [("Nature Methods", ["1548-7091", "1548-7105"]), ("eLife", ["2050-084X"]), ("Cell Reports", ["2211-1247"])]
CATEGORIES = ["cell biology", "bioinformatics", "ecology"]


class Response:
    def __init__(self, content, status=200):
        self.content = content.encode() if isinstance(content, str) else json.dumps(content).encode()
        self.status_code, self.ok, self.text = status, status < 400, self.content.decode()

    def json(self):
        return json.loads(self.content)


class Services:
    def __init__(self, days=60, per_day=6, seed=1):
        rng = random.Random(seed)
        self.papers, self.down, self.calls, self.links, self.fetched = [], set(), [], [], []
        self.registered = set()             # DOIs of no paper here that doi.org knows all the same
        for age in range(days):
            for n in range(per_day):
                topic = rng.choice(list(TOPICS))
                words = TOPICS[topic].split()
                rng.shuffle(words)
                preprint = n % 2 == 0
                number = len(self.papers)
                journal, issns = rng.choice(JOURNALS)
                filler = "we show that cells protein analysis reveals function model data results suggest mechanism".split()
                body = " ".join(rng.choice(words if rng.random() < .35 else filler) for _ in range(90))
                self.papers.append({
                    "topic": topic, "day": date.today() - timedelta(days=age), "preprint": preprint,
                    "doi": f"10.64898/2026.01.01.{number:06d}" if preprint else f"10.5555/journal.{number}",
                    "pmid": str(40000000 + number), "journal": journal, "issns": issns,
                    "category": rng.choice(CATEGORIES), "abstract": body.capitalize() + ".", "types": ["Journal Article"],
                    "title": f"{words[0].capitalize()} and {words[1]} shape {words[2]} in {words[3]} ({number})",
                    "in_pubmed": n % 6 != 1, "refs": [f"W{rng.randrange(10**6)}" for _ in range(20)]})

    def paper(self, topic, preprint=False, **match):
        return next(p for p in self.papers if p["topic"] == topic and p["preprint"] == preprint
                    and all(p[key] == value for key, value in match.items()))

    def request(self, method, url, params=None, data=None, **kwargs):
        host = url.split("/")[2]
        self.calls.append(url)
        if host in self.down:
            return Response("Service unavailable", 503)
        if host == "doi.org":
            known = url.split("/handles/")[1] in self.registered.union(paper["doi"] for paper in self.papers)
            return Response({"responseCode": 1} if known else {"responseCode": 100}, 200 if known else 404)
        if "biorxiv" in host:
            return self.biorxiv(url, params or {})
        if "openalex" in host:
            return self.openalex(url, params or {})
        if "crossref" in host:
            return self.crossref(url, params or {})
        return self.pubmed(url, data)

    def between(self, start, end):
        return [p for p in self.papers if start <= p["day"].isoformat() <= end]

    # bioRxiv
    def biorxiv(self, url, params):
        parts = url.split("biorxiv.org/")[1].split("/")
        if parts[0] == "pubs":
            rows = [{"preprint_doi": a, "published_doi": b} for a, b in self.links] if parts[4] == "0" else []
            return Response({"messages": [{"status": "ok", "count": len(rows), "total": str(len(rows))}], "collection": rows})
        if parts[-2] == "na":
            rows = [self.biorxiv_row(p) for p in self.papers if p["doi"] == "/".join(parts[2:4])]
            return Response({"messages": [{"status": "ok", "category": "all"}], "collection": rows})
        category = params.get("category", "all").replace("_", " ")
        rows = [self.biorxiv_row(p) for p in self.between(parts[2], parts[3]) if p["preprint"] and category in ("all", p["category"])]
        if not rows:
            return Response({"messages": [{"status": "no posts found"}], "collection": []})
        cursor = int(parts[4])
        if cursor >= len(rows):
            return Response({"messages": [{"status": "no posts found"}], "collection": []})
        page = rows[cursor:cursor + 30]
        return Response({"messages": [{"status": "ok", "cursor": cursor, "count": len(page), "total": str(len(rows))}],
                         "collection": page})

    @staticmethod
    def biorxiv_row(p):
        return {"title": p["title"], "authors": "Example, A. B.; Sample, C.", "doi": p["doi"], "date": str(p["day"]),
                "version": "1", "type": "new results", "category": p["category"], "abstract": p["abstract"],
                "published": "NA", "server": "bioRxiv"}

    # Crossref
    def crossref(self, url, params):
        for work in self.works:
            if url.endswith(f"/W{work['number']}"):
                return Response(self.authored(work))
        if "/works/" in url:
            rows = [p for p in self.papers if p["doi"] == url.split("/works/")[1]]
            return Response({"message": self.crossref_row(rows[0])}) if rows else Response("Resource not found.", 404)
        filters = params["filter"]
        issns = set(re.findall(r"issn:([\dX-]+)", filters))
        start = re.search(r"from-created-date:([\d-]+)", filters)[1]
        end = re.search(r"until-created-date:([\d-]+)", filters)[1]
        rows = [self.crossref_row(p) for p in self.between(start, end) if not p["preprint"] and issns & set(p["issns"])]
        return Response({"status": "ok", "message": {"total-results": len(rows), "items": rows, "next-cursor": "x"}})

    @staticmethod
    def crossref_row(p):
        return {"DOI": p["doi"].upper(), "title": [p["title"].replace(" and ", " &amp; ")], "ISSN": p["issns"],
                "container-title": [p["journal"]], "type": "journal-article",
                "author": [{"given": "A.", "family": "Example", "sequence": "first", "affiliation": []}],
                "created": {"date-time": f"{p['day']}T10:02:29Z"}, "published": {"date-parts": [[2026, 11]]}}

    # OpenAlex
    people, works = [], []          # [(id, name, ORCID)], and what they wrote: see written() in the tests

    stray = set()                   # numbers of works listed although none of the authors asked for wrote them

    def authored(self, work, most=None):
        return {"id": f"https://openalex.org/W{work['number']}", "ids": {"pmid": f"https://pubmed.ncbi.nlm.nih.gov/{50000000 + work['number']}"} if "doi" not in work else {},
                "doi": f"https://doi.org/{work.get('doi', '10.7777/w' + str(work['number']))}", "title": work["title"], "publication_date": work["date"], "type": work["type"],
                "primary_location": {"raw_source_name": work["journal"], "source": {"display_name": work["journal"], "issn": work["issn"]}},
                "authorships": [{"author": {"id": f"https://openalex.org/{key}", "display_name": key}, "raw_author_name": {"A5000000001": "Ada", "A5000000002": "Bob"}.get(key)}
                                for key in work["by"][:most]],
                "abstract_inverted_index": {"order": [6], "The": [0], "words": [1], "of": [2], str(work["number"]): [3], "are": [4], "in": [5]}}

    def by_authors(self, params):
        """A list names the first 100 authors of a work only."""
        authors, start = (part.split(":", 1)[1] for part in params["filter"].split(","))
        rows = [work for work in self.works if (set(work["by"]) & set(authors.split("|")) or work["number"] in self.stray) and work["date"] >= start]
        at = 0 if params["cursor"] == "*" else int(params["cursor"])
        return Response({"meta": {"count": len(rows), "next_cursor": str(at + 2) if at + 2 < len(rows) else None},
                         "results": [self.authored(work, 100) for work in rows[at:at + 2]]})

    def openalex(self, url, params):
        if url.endswith("/authors"):
            field, _, wanted = params.get("filter", "").partition(":")
            rows = [row for row in self.people if (row[2 if field == "orcid" else 0] in wanted.split("|") if field else params["search"].lower() in row[1].lower())]
            return Response({"results": [{"id": f"https://openalex.org/{key}", "display_name": name, "orcid": orcid and f"https://orcid.org/{orcid}", "works_count": 1234, "topics": [{"display_name": "Transporters"}],
                                          "last_known_institutions": [{"display_name": "Example University"}]} for key, name, orcid in rows]})
        if params.get("filter", "").startswith("authorships"):
            return self.by_authors(params)
        def work(p):
            return {"id": f"https://openalex.org/W{p['pmid']}", "doi": f"https://doi.org/{p['doi']}",
                    "referenced_works": [f"https://openalex.org/{ref}" for ref in p["refs"]]}
        for work in self.works:
            if url.endswith(f"/W{work['number']}"):
                return Response(self.authored(work))
        if "/works/" in url:
            rows = [p for p in self.papers if url.endswith(p["doi"])]
            return Response(work(rows[0])) if rows else Response("Not found", 404)
        asked = params["filter"].removeprefix("doi:").split("|")
        rows = [work(p) for p in self.papers if p["doi"] in asked]
        return Response({"meta": {"count": len(rows)}, "results": rows})

    # PubMed
    def pubmed(self, url, data):
        if "esearch" in url:
            term = data["term"]
            found = [p for p in self.papers if p["in_pubmed"] and not p["preprint"] and (
                any(f'"{issn}"[ta]' in term for issn in p["issns"]) or f'"{p["doi"]}"[aid]' == term)]
            if "mindate" in data:
                start, end = (data[key].replace("/", "-") for key in ("mindate", "maxdate"))
                found = [p for p in found if start <= p["day"].isoformat() <= end]
            return Response({"esearchresult": {"count": str(len(found)), "idlist": [p["pmid"] for p in found][:int(data["retmax"])]}})
        asked = set(data["id"].split(","))
        self.fetched += asked
        page = [p for p in self.papers if p["pmid"] in asked]
        return Response("<PubmedArticleSet>" + "".join(map(self.pubmed_row, page)) + "</PubmedArticleSet>")

    @staticmethod
    def pubmed_row(p):
        year, month, day = str(p["day"]).split("-")
        types = "".join(f"<PublicationType>{t}</PublicationType>" for t in p["types"])
        return f"""<PubmedArticle><MedlineCitation><PMID Version="1">{p['pmid']}</PMID><Article>
            <Journal><ISSN IssnType="Electronic">{p['issns'][-1]}</ISSN><JournalIssue><PubDate><Year>{year}</Year>
            <Month>Dec</Month></PubDate></JournalIssue><Title>{p['journal']}</Title></Journal>
            <ArticleTitle>{escape(p['title'])}.</ArticleTitle>
            <Abstract><AbstractText Label="RESULTS">{escape(p['abstract'])} In <i>vivo</i>.</AbstractText></Abstract>
            <AuthorList><Author><LastName>Example</LastName><ForeName>Ada B</ForeName></Author>
            <Author><CollectiveName>Sample Consortium</CollectiveName></Author></AuthorList>
            <PublicationTypeList>{types}</PublicationTypeList></Article>
            <MedlineJournalInfo><ISSNLinking>{p['issns'][0]}</ISSNLinking></MedlineJournalInfo></MedlineCitation>
            <PubmedData><History><PubMedPubDate PubStatus="entrez"><Year>{year}</Year><Month>{int(month)}</Month>
            <Day>{int(day)}</Day></PubMedPubDate></History><ArticleIdList><ArticleId IdType="doi">{p['doi']}</ArticleId>
            </ArticleIdList><ReferenceList><Reference><ArticleIdList><ArticleId IdType="doi">10.9999/wrong</ArticleId>
            </ArticleIdList></Reference></ReferenceList></PubmedData></PubmedArticle>"""
