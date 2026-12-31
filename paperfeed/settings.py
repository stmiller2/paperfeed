"""User settings, stored as settings.json in the data folder. Nothing field-specific is hard-coded elsewhere."""
import json
import uuid

from paperfeed import db

DEFAULTS = {
    "tabs": [],               # see new_tab
    "journals": [],           # [{"name", "issns": [...]}]
    "categories": [],         # bioRxiv categories
    "pubmed_queries": [],     # extra PubMed searches, not limited to the journal list
    "cutoff": 50,             # 50 is halfway between an ordinary paper and a typical pick. A tab can have its own
    "wildcards": 2,           # papers drawn at random from below the cutoff, shown separately
    "look_back_days": 14,         # how far back to look, for a new source and, once raised, for the others too
    "email": "",              # sent to PubMed and Crossref so they can contact you about problems
    "ncbi_key": "",           # optional, raises PubMed's rate limit
    "openalex_key": "",       # optional; OpenAlex supplies reference lists
    "model": "NeuML/pubmedbert-base-embeddings",
}

TAB_COLORS = 8

OLD_NAMES = {"show_above": "cutoff", "explore_number": "wildcards", "first_days": "look_back_days",     # until database version 8
             "include_terms": "required_terms", "exclude_terms": "excluded_terms"}

BIORXIV_CATEGORIES = [
    "animal behavior and cognition", "biochemistry", "bioengineering", "bioinformatics", "biophysics",
    "cancer biology", "cell biology", "developmental biology", "ecology", "evolutionary biology", "genetics",
    "genomics", "immunology", "microbiology", "molecular biology", "neuroscience", "paleontology", "pathology",
    "pharmacology and toxicology", "physiology", "plant biology", "scientific communication and education",
    "synthetic biology", "systems biology", "zoology",
]

# Every entry was checked against Crossref in December 2026.
STARTER_JOURNALS = [
    {"name": name, "issns": issns.split()} for name, issns in [
        ("Cell", "0092-8674 1097-4172"),
        ("Cell Reports", "2211-1247"),
        ("Cell Stem Cell", "1934-5909 1875-9777"),
        ("Cell Systems", "2405-4712 2405-4720"),
        ("Current Biology", "0960-9822 1879-0445"),
        ("Developmental Cell", "1534-5807 1878-1551"),
        ("eLife", "2050-084X"),
        ("Genes & Development", "0890-9369 1549-5477"),
        ("Genome Biology", "1474-760X"),
        ("Genome Research", "1088-9051 1549-5469"),
        ("Immunity", "1074-7613 1097-4180"),
        ("Journal of Cell Biology", "0021-9525 1540-8140"),
        ("Molecular Cell", "1097-2765 1097-4164"),
        ("Molecular Systems Biology", "1744-4292"),
        ("Nature", "0028-0836 1476-4687"),
        ("Nature Biotechnology", "1087-0156 1546-1696"),
        ("Nature Cell Biology", "1465-7392 1476-4679"),
        ("Nature Chemical Biology", "1552-4450 1552-4469"),
        ("Nature Communications", "2041-1723"),
        ("Nature Ecology & Evolution", "2397-334X"),
        ("Nature Genetics", "1061-4036 1546-1718"),
        ("Nature Immunology", "1529-2908 1529-2916"),
        ("Nature Medicine", "1078-8956 1546-170X"),
        ("Nature Methods", "1548-7091 1548-7105"),
        ("Nature Microbiology", "2058-5276"),
        ("Nature Neuroscience", "1097-6256 1546-1726"),
        ("Nature Structural & Molecular Biology", "1545-9993 1545-9985"),
        ("Neuron", "0896-6273 1097-4199"),
        ("Nucleic Acids Research", "0305-1048 1362-4962"),
        ("PLOS Biology", "1544-9173 1545-7885"),
        ("PNAS", "0027-8424 1091-6490"),
        ("Science", "0036-8075 1095-9203"),
        ("Science Advances", "2375-2548"),
        ("The EMBO Journal", "0261-4189 1460-2075"),
    ]
]


def load():
    path = db.data_dir() / "settings.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for part in [saved, *saved.get("tabs", [])]:
        for old, new in OLD_NAMES.items():
            if old in part:
                part.setdefault(new, part.pop(old))
    # Filters used to apply to every tab; older settings files are read as if each tab had them.
    shared = {name: saved.pop(name, []) for name in ("required_terms", "excluded_terms")}
    saved.pop("weekly_number", None)
    values = {**json.loads(json.dumps(DEFAULTS)), **saved}
    for tab in values["tabs"]:
        for name, terms in shared.items():
            tab.setdefault(name, list(terms))
        tab.pop("ignored_words", None)          # a setting that was dropped
        tab.setdefault("cutoff", None)
        tab.setdefault("authors", None)
        if "color" not in tab:
            tab["color"] = free_color(values["tabs"])
    values["tabs"].sort(key=lambda tab: tab["authors"] is not None)       # tabs that follow authors come after the others
    return values


def save(values):
    path = db.data_dir() / "settings.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(values, indent=2, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def new_tab(name, description="", required_terms=(), excluded_terms=(), cutoff=None, authors=None):
    return {
        "id": uuid.uuid4().hex[:8],
        "name": name.strip(),
        "description": description.strip(),
        "required_terms": list(required_terms),     # if set, a paper with an abstract must contain at least one
        "excluded_terms": list(excluded_terms),     # a paper containing any of these is left out of the tab
        "cutoff": cutoff,                           # instead of the general one, or None to follow it
        "authors": authors,                         # [{"id", "name"}] for a tab that lists the new papers of these people, else None
    }


def topic_tabs(values):
    """The tabs that rank papers. The others follow authors, and list everything by them."""
    return [tab for tab in values["tabs"] if tab["authors"] is None]


def followed_authors(values):
    """{OpenAlex id: name}"""
    return {author["id"]: author["name"] for tab in values["tabs"] for author in tab["authors"] or []}


def cutoff(values, tab_id):
    """The displayed score from which a tab shows papers."""
    return next((tab["cutoff"] for tab in values["tabs"] if tab["id"] == tab_id), None) or values["cutoff"]


def free_color(tabs):
    """The least used of the interface's tab colors (--tab-0 to --tab-7), so a tab keeps its color when moved."""
    used = [tab["color"] for tab in tabs if "color" in tab]
    return min(range(TAB_COLORS), key=lambda color: (used.count(color), color))


def add_journals(values, journals):
    known = {issn for journal in values["journals"] for issn in journal["issns"]}
    for journal in journals:
        if journal["issns"] and not known & set(journal["issns"]):
            values["journals"].append(journal)
            known |= set(journal["issns"])
    values["journals"].sort(key=lambda journal: journal["name"].lower())
