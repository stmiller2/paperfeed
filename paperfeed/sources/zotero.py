"""Zotero. Reads and writes through the desktop app's local API (no account), or reads a CSL JSON export.

Writing needs Zotero 10. The first time, Zotero asks you to allow it. "Always Allow" gives a key that keeps working,
"Allow" one that works once.

Docs: https://www.zotero.org/support/dev/web_api/v3/local_api
"""
import json
import uuid

import requests

from paperfeed.sources.http import SourceError
from paperfeed.text import clean_doi, record, title_key

LOCAL = "http://localhost:23119/api/"
BASE = LOCAL + "users/0/"
PARTICLES = {"da", "de", "del", "della", "der", "di", "dos", "du", "el", "la", "le", "ten", "ter", "van", "von"}
SUFFIXES = {"jr", "jr.", "sr", "sr.", "ii", "iii", "iv"}
PAPER_TYPES = {"journalArticle", "preprint", "conferencePaper", "manuscript", "report"}
CSL_TYPES = {"article-journal", "article", "paper-conference", "manuscript", "report"}


def send(method, url, headers=(), timeout=60, **options):
    try:
        return requests.request(method, url, headers={"Zotero-API-Version": "3", **dict(headers)}, timeout=timeout, **options)
    except requests.Timeout as error:
        raise SourceError("Zotero did not answer in time. If it is asking for permission, answer there and try again.") from error
    except requests.RequestException as error:
        raise SourceError("Zotero is not running on this computer. Open it and try again.") from error


def get(path, **options):
    response = send("GET", BASE + path, **options)
    if response.status_code == 403:
        raise SourceError("Zotero refused the connection. In Zotero, open Settings, then Advanced, and turn on "
                          "\"Allow other applications on this computer to communicate with Zotero\".")
    if not response.ok:
        raise SourceError(f"Zotero answered with HTTP {response.status_code}")
    return response.json()


def collections():
    rows = {row["key"]: row["data"] for row in get("collections")}

    def full_name(key):
        parent = rows[key].get("parentCollection")
        return (full_name(parent) + " / " if parent in rows else "") + rows[key]["name"]

    return sorted(({"key": key, "name": full_name(key)} for key in rows), key=lambda row: row["name"].lower())


def ask_permission(server):
    """Zotero shows a dialog and answers once you do. Returns (key, whether it keeps working)."""
    response = send("POST", LOCAL + "local/authorize", {"Zotero-Server-ID": server}, timeout=180, json={"appName": "paperfeed"})
    if response.status_code == 403:
        raise SourceError("Zotero was not allowed to add papers. Try again and choose Always Allow.")
    if response.status_code == 429:
        raise SourceError("Zotero was asked too often. Wait a minute and try again.")
    if not response.ok:
        raise SourceError(f"Zotero answered with HTTP {response.status_code}")
    return response.json()["key"], bool(response.json().get("remember"))


def write(method, path, body, key, headers):
    """Returns (response, key to keep for next time)."""
    server = send("GET", LOCAL).headers.get("Zotero-Server-ID")
    if not server:
        raise SourceError("Adding papers needs Zotero 10 or newer. In Zotero, choose Help, then Check for Updates.")
    keep = key
    for attempt in range(2):
        if not key:
            key, lasting = ask_permission(server)
            keep = key if lasting else ""
        response = send(method, BASE + path, {**headers, "Zotero-Server-ID": server, "Zotero-API-Key": key}, json=body)
        if response.status_code != 401:
            break
        key = ""                        # withdrawn in Zotero's settings, or already used
    if response.status_code == 403:
        raise SourceError("Zotero refused to change your library.")
    if response.status_code == 412:
        raise SourceError("That item changed in Zotero just now. Try again.")
    if not response.ok:
        raise SourceError(f"Zotero answered with HTTP {response.status_code}")
    return response, keep


def find_item(paper):
    """The paper's entry in your library, or None."""
    query = {"q": paper["doi"], "qmode": "everything"} if paper["doi"] else {"q": paper["title"], "qmode": "titleCreatorYear"}
    for row in get("items", params={**query, "limit": 50}):
        data = row.get("data", {})
        if data.get("itemType") in ("attachment", "note", "annotation"):
            continue
        doi = clean_doi(data.get("DOI")) or clean_doi(data.get("extra"))
        if (paper["doi"] and doi == paper["doi"]) or title_key(data.get("title", "")) == title_key(paper["title"]):
            return row
    return None


def add(paper, collection, key=""):
    """Add a paper to a collection ("" for the library alone), or file it there if you already have it.

    Returns (whether it was already there, key to keep for next time).
    """
    row = find_item(paper)
    if row:
        inside = row["data"].get("collections", [])
        if not collection or collection in inside:
            return True, key
        _, key = write("PATCH", f"items/{row['key']}", {"collections": [*inside, collection]}, key,
                       {"If-Unmodified-Since-Version": str(row["version"])})
        return False, key
    response, key = write("POST", "items", [new_item(paper, collection)], key, {"Zotero-Write-Token": uuid.uuid4().hex})
    failed = response.json().get("failed")
    if failed:
        raise SourceError(f"Zotero could not add it: {next(iter(failed.values())).get('message', 'no reason given')}")
    return False, key


def new_item(paper, collection):
    authors = json.loads(paper["authors"]) if isinstance(paper["authors"], str) else paper["authors"]
    item = {"itemType": "preprint" if paper["kind"] == "preprint" else "journalArticle", "title": paper["title"],
            "abstractNote": paper["abstract"], "creators": [creator(name) for name in authors], "date": paper["published"],
            "DOI": paper["doi"] or "", "url": f"https://doi.org/{paper['doi']}" if paper["doi"] else "",
            "extra": f"PMID: {paper['pmid']}" if paper["pmid"] else "", "tags": [], "relations": {},
            "collections": [collection] if collection else []}
    item["repository" if item["itemType"] == "preprint" else "publicationTitle"] = paper["journal"]
    return item


def creator(name):
    """Splits a full name. The last word is the surname, with any "van der" before it or "Jr" after it."""
    words = name.split()
    if len(words) < 2:
        return {"creatorType": "author", "name": name}
    end = len(words) - 1 if len(words) > 2 and words[-1].lower() in SUFFIXES else len(words)
    start = end - 1
    while start > 1 and words[start - 1] in PARTICLES:
        start -= 1
    return {"creatorType": "author", "firstName": " ".join(words[:start]), "lastName": " ".join(words[start:])}


def items(collection_key):
    """Returns (papers, failed): pairs of (record, date added to Zotero), and pairs of (title, reason)."""
    path = f"collections/{collection_key}/items/top" if collection_key else "items/top"
    found, failed = [], []
    for row in get(path):
        data = row.get("data", {})
        kind, title = data.get("itemType", ""), data.get("title", "")
        if kind == "note":
            continue
        if kind == "attachment":
            failed.append((title or data.get("filename") or "A file", "a file with no paper details in Zotero"))
        elif kind not in PAPER_TYPES:
            failed.append((title or "Untitled", f"a {plain(kind)}, not a paper"))
        elif not title:
            failed.append((data.get("DOI") or "Untitled", "has no title in Zotero"))
        else:
            try:
                found.append(read_item(row, data))
            except Exception as error:          # one odd entry must not lose the rest
                failed.append((title, f"could not be read ({type(error).__name__})"))
    return found, failed


def plain(kind):
    """bookSection -> book section"""
    return "".join(f" {letter.lower()}" if letter.isupper() else letter for letter in kind) or "unknown item"


def read_item(row, data):
    authors = [person.get("name") or f"{person.get('firstName', '')} {person.get('lastName', '')}".strip()
               for person in data.get("creators", []) if person.get("creatorType") == "author"]
    added = data.get("dateAdded", "")[:10]
    return record(
        doi=clean_doi(data.get("DOI")) or clean_doi(data.get("extra")) or clean_doi(data.get("url")),
        title=data["title"], abstract=data.get("abstractNote", ""), authors=authors,
        journal=data.get("publicationTitle") or data.get("repository") or "",
        kind="preprint" if data["itemType"] == "preprint" else "journal",
        published=row.get("meta", {}).get("parsedDate") or data.get("date", ""), seen_date=added, source="import"), added


def read_export(content):
    """Zotero: right-click a collection, Export Collection, format CSL JSON. Returns the same as items()."""
    try:
        rows = json.loads(content)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError
    except ValueError as error:
        raise SourceError("That file is not a CSL JSON export") from error
    found, failed = [], []
    for row in rows:
        title, kind = row.get("title"), row.get("type", "")
        if kind not in CSL_TYPES:
            failed.append((title or "Untitled", f"a {kind.replace('-', ' ') or 'unknown item'}, not a paper"))
        elif not title:
            failed.append((row.get("DOI") or "Untitled", "has no title"))
        else:
            try:
                parts = (row.get("issued", {}).get("date-parts") or [[]])[0]
                found.append((record(
                    doi=row.get("DOI"), title=title, abstract=row.get("abstract", ""),
                    authors=[f"{a.get('given', '')} {a.get('family', '')}".strip() for a in row.get("author", [])],
                    journal=row.get("container-title", ""), published="-".join(str(part).zfill(2) for part in parts),
                    seen_date="", source="import"), ""))
            except Exception as error:
                failed.append((title, f"could not be read ({type(error).__name__})"))
    return found, failed
