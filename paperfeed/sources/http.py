"""Shared HTTP: several requests at once within each service's limits, retries, and errors that say which service failed."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

import requests

from paperfeed import __version__


class SourceError(Exception):
    pass


# host: (seconds between requests, how many may run at once). PubMed: 3 a second without a key. Crossref: 3 a second and
# 3 at once for those who give an email address, else one. Going right up to that got a year of requests refused, as the
# network can bunch them together, so this stays well below. bioRxiv and OpenAlex: no such figure found, so kept modest.
LIMITS = {"eutils.ncbi.nlm.nih.gov": (0.36, 4), "api.crossref.org": (0.6, 2), "api.crossref.org, no email": (1.5, 1),
          "api.biorxiv.org": (0.2, 6), "api.openalex.org": (0.15, 4)}
running = {name: threading.BoundedSemaphore(at_once) for name, (_, at_once) in LIMITS.items()}
next_call = {}
delay_lock = threading.Lock()
session = requests.Session()        # keeps connections open, which saves setting one up for every request


def wait_turn(name):
    delay = LIMITS.get(name, (0, 0))[0]
    with delay_lock:
        turn = max(next_call.get(name, 0), time.monotonic())
        next_call[name] = turn + delay
    time.sleep(max(turn - time.monotonic(), 0))


def hold_off(name, seconds):
    """Make every request to a service wait, also those of other threads. While they went on, it kept refusing all of them."""
    with delay_lock:
        next_call[name] = max(next_call.get(name, 0), time.monotonic() + seconds)


def together(function, items):
    """[function(item) for item in items], waiting for all of them at the same time. The limits above still hold."""
    items = list(items)
    if len(items) < 2:
        return [function(item) for item in items]
    with ThreadPoolExecutor(min(len(items), 8)) as pool:
        return list(pool.map(function, items))


PAUSES = [5, 15, 30, 60]        # seconds to leave a service alone after it said there were too many requests
PATIENCE = 120                  # seconds after which a request that keeps failing is left for the next update


def request(method, url, tries=5, missing_ok=False, **kwargs):
    """Returns the response, or None for a 404 when missing_ok is set."""
    host = limit = url.split("/")[2]
    if host == "api.crossref.org" and "mailto" not in (kwargs.get("params") or {}):
        limit += ", no email"
    headers = {"User-Agent": f"paperfeed/{__version__} (personal literature feed)"}
    problem, refused, began = "", False, time.monotonic()
    for attempt in range(tries):
        if attempt and not refused:
            if time.monotonic() - began > PATIENCE:     # a struggling service can take a minute to say so, each time
                break
            time.sleep(2 ** attempt)
        refused = False
        try:
            with running.get(limit, nullcontext()):
                wait_turn(limit)
                response = session.request(method, url, headers=headers, timeout=90, **kwargs)
        except requests.RequestException as error:
            problem = f"{host} could not be reached ({type(error).__name__})"
            continue
        if response.ok:
            return response
        if response.status_code == 404 and missing_ok:
            return None
        if response.status_code == 429:
            refused, asked = True, response.headers.get("Retry-After", "")
            hold_off(limit, min(int(asked), 120) if asked.isdigit() else PAUSES[min(attempt, len(PAUSES) - 1)])
        problem = f"{host} answered with HTTP {response.status_code}: {response.text[:200]}"
        # Crossref now and then calls a cursor invalid that is fine a moment later, even the one that starts a list.
        passing = response.status_code in (408, 429) or response.status_code >= 500 or "cursor-invalid" in response.text[:500]
        if not passing:
            break
    raise SourceError(problem)


def online():
    """Whether there is an internet connection: any answer will do."""
    for url in ("https://api.crossref.org", "https://eutils.ncbi.nlm.nih.gov"):
        try:
            session.request("HEAD", url, timeout=10)
            return True
        except requests.RequestException:
            continue
    return False


def get_json(url, params=None, **kwargs):
    response = request("GET", url, params=params, **kwargs)
    if response is None:
        return None
    try:
        return response.json()
    except ValueError as error:
        raise SourceError(f"{url.split('/')[2]} did not return JSON: {response.text[:200]}") from error
