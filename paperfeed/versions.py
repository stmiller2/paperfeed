"""Records that are one paper: a preprint and its journal version, or versions that a journal gives a DOI each.

Records are linked by published_doi (on a preprint: the DOI of its journal version) or by an identical title.
link_versions() fills in published_doi at each update. Everything else asks shown_instead().
"""
import json
import re

from paperfeed.text import title_code

ALIKE = 0.6                 # share of the abstract's words a preprint and its journal version have in common
SAME_AUTHORS = 0.5


def shown_instead(conn):
    """{paper id: id of the record that stands for the paper}, for every record of a paper that has several.

    One in the feed goes before one that is not, a journal before a preprint, and one in PubMed before others.
    """
    pairs = conn.execute("""SELECT a.id, b.id FROM papers a JOIN papers b ON b.doi = a.published_doi
                            WHERE a.published_doi > '' AND a.kind = 'preprint'""").fetchall()
    for (title_key,) in conn.execute("SELECT title_key FROM papers GROUP BY title_key HAVING count(*) > 1 AND title_key != 0").fetchall():
        same = [paper_id for paper_id, in conn.execute("SELECT id FROM papers WHERE title_key=?", (title_key,))]
        pairs += [(same[0], other) for other in same[1:]]
    members = {}                # paper id -> all records of that paper
    for first, second in pairs:
        together = members.get(first, {first}) | members.get(second, {second})
        members.update(dict.fromkeys(together, together))
    rank = {row["id"]: (row["status"] == "feed", row["kind"] == "journal", row["pmid"] is not None, -row["id"]) for row in conn.execute(
        "SELECT id, status, kind, pmid FROM papers WHERE id IN (SELECT value FROM json_each(?))", (json.dumps(list(members)),))}
    return {paper_id: max(together, key=rank.get) for paper_id, together in members.items()}


def records_of(conn, paper_id):
    """The ids of all records of a paper, this one included."""
    shown = shown_instead(conn)
    main = shown.get(paper_id, paper_id)
    return [paper_id, *(other for other, its_main in shown.items() if its_main == main and other != paper_id)]


def link_versions(conn, pairs):
    """Record which journal paper a preprint became: from bioRxiv's list, identical titles, or the same authors and text."""
    for preprint, published in pairs:
        conn.execute("UPDATE papers SET published_doi=? WHERE doi=? AND kind='preprint' AND published_doi != ?", (published, preprint, published))
    conn.execute(
        """UPDATE papers SET published_doi = (
               SELECT j.doi FROM papers j WHERE j.title_key = papers.title_key AND j.kind='journal' AND j.doi IS NOT NULL)
           WHERE kind='preprint' AND published_doi='' AND title_key != 0 AND EXISTS (
               SELECT 1 FROM papers j WHERE j.title_key = papers.title_key AND j.kind='journal' AND j.doi IS NOT NULL)""")
    link_retitled(conn)


def link_retitled(conn):
    """Titles often change on publication, and bioRxiv's list runs behind. Only looks at papers added since the last time."""
    from paperfeed import db
    checked = int(db.get_meta(conn, "versions_checked", 0))
    newest = conn.execute("SELECT coalesce(max(id), 0) FROM papers").fetchone()[0]
    if newest == checked:
        return
    by_author = {}              # surname of a journal paper's first or last author -> [(id, doi, all surnames)]
    preprints = []
    for paper_id, doi, kind, authors in conn.execute("""SELECT id, doi, kind, authors FROM papers
            WHERE doi IS NOT NULL AND (kind='journal' OR published_doi='')""").fetchall():
        names = surnames(authors)
        if len(names) < 2:
            continue
        if kind == "preprint":
            preprints.append((paper_id, names))
        else:
            for name in {names[0], names[-1]}:
                by_author.setdefault(name, []).append((paper_id, doi, set(names)))
    words = {}

    def words_of(paper_id):
        if paper_id not in words:
            row = conn.execute("SELECT title, abstract FROM papers WHERE id=?", (paper_id,)).fetchone()
            words[paper_id] = long_words(row)
        return words[paper_id]

    for paper_id, names in preprints:
        for journal_id, doi, others in [paper for name in {names[0], names[-1]} for paper in by_author.get(name, [])]:
            shared = len(others & set(names))
            if max(paper_id, journal_id) <= checked or shared < 2 or shared < SAME_AUTHORS * min(len(others), len(set(names))):
                continue
            if same_text(words_of(paper_id), words_of(journal_id)):
                conn.execute("UPDATE papers SET published_doi=? WHERE id=?", (doi, paper_id))
                break
    db.set_meta(conn, "versions_checked", newest)


def surnames(authors):
    """From the stored list of names, each written with the given name first."""
    return [name.split()[-1].lower() for name in json.loads(authors) if name.split()]


def long_words(paper):
    return set(re.findall(r"[^\W\d_]{5,}", f"{paper['title']} {paper['abstract']}".lower()))


def same_text(first, second):
    """Given the long_words of two papers by the same authors. In December 2026, versions of one paper shared 0.88 or more
    of them, and different papers from one lab at most 0.39."""
    shorter = min(len(first), len(second))
    return shorter >= 20 and len(first & second) >= ALIKE * shorter


def other_version(conn, paper):
    """The stored record of the same journal article under another version's DOI, such as eLife's 10.7554/elife.108403.4."""
    base = re.fullmatch(r"(10\..+)\.\d", paper["doi"] or "")
    dois = [paper["doi"], *(f"{paper['doi']}.{n}" for n in range(1, 10))] if not base else [base[1], *(f"{base[1]}.{n}" for n in range(1, 10))]
    for row in conn.execute(f"SELECT * FROM papers WHERE doi IN ({','.join('?' * len(dois))}) AND kind='journal'", dois):
        # Some journals simply number their papers this way, so the text has to agree as well.
        if set(row["issns"].split()) & set(paper["issns"]) and (
                row["title_key"] and row["title_key"] == title_code(paper["title"]) or same_text(long_words(row), long_words(paper))):
            return row
    return None
