"""Turning papers into vectors.

Two methods with the same output (one unit-length row per text):
- a scientific sentence-transformers model, run on this computer, cached per paper in the database
- TF-IDF word weights, used when that model is not installed or will not load
"""
import hashlib
import importlib.util
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from scipy import sparse

from paperfeed import db

TFIDF = "word matching"
loaded = {}         # model name -> model, or the exception that stopped it loading
loading = threading.Lock()
reader = ThreadPoolExecutor(1)
ahead = []          # what read_ahead() started


def paper_text(row):
    return f"{row['title']}. {row['abstract']}".strip()


def fingerprint(model_name, text):
    """Tells whether a stored vector is still right: it changes with the text and with the model."""
    return hashlib.sha1(f"{model_name}\n{text}".encode()).digest()[:8]


def shrink(vector):
    """One byte per number instead of four. Displayed scores change by a point at most; with half a byte, by up to 13."""
    return np.round(vector * (127 / np.abs(vector).max())).astype(np.int8).tobytes()


def restore(stored):
    """The vectors as rows of length 1, which is all that is ever used of them."""
    rows = np.frombuffer(b"".join(stored), dtype=np.int8).reshape(len(stored), -1).astype(np.float32)
    return rows / np.linalg.norm(rows, axis=1, keepdims=True)


def load_model(name, progress=lambda message: None):
    with loading:                   # it may already be on its way: see read_ahead
        if name not in loaded:
            if importlib.util.find_spec("sentence_transformers") is None:
                loaded[name] = ImportError("sentence-transformers is not installed")
            else:
                progress("Loading the text model (the first time, this downloads about 440 MB)")
                try:
                    from sentence_transformers import SentenceTransformer
                    loaded[name] = SentenceTransformer(name)
                except Exception as error:
                    loaded[name] = error
        return loaded[name]


def encode(model, texts):
    return model.encode(texts, normalize_embeddings=True, show_progress_bar=False).astype(np.float32)


def read_ahead(name, texts):
    """Read new texts in the background while more are being downloaded. vectors() collects the results."""
    if name == TFIDF or not texts:
        return

    def read():
        model = load_model(name)
        return dict(zip(texts, encode(model, texts))) if not isinstance(model, Exception) else {}

    ahead.append(reader.submit(read))


def note_method(conn, method):
    if db.get_meta(conn, "method") != method:       # writing locks the database, so only when needed, and not for long
        db.set_meta(conn, "method", method)
        conn.commit()


def vectors(conn, rows, extra_texts, model_name, progress):
    """Returns (paper matrix, extra text matrix, method). The model is loaded only if a text is new.

    Without a model both are None and the method is TFIDF: see tfidf().
    """
    prints = {row["id"]: fingerprint(model_name, paper_text(row)) for row in rows}
    extra_prints = [fingerprint(model_name, text) for text in extra_texts]
    cached, extra_cached = {}, {}
    if model_name != TFIDF:
        cached = {row["paper_id"]: row["vector"] for row in conn.execute("SELECT * FROM vectors") if prints.get(row["paper_id"]) == row["made_from"]}
        extra_cached = {row["made_from"]: row["vector"] for row in conn.execute("SELECT * FROM described")}

    def save(row, vector):
        cached[row["id"]] = shrink(vector)
        conn.execute("INSERT OR REPLACE INTO vectors VALUES (?,?,?)", (row["id"], prints[row["id"]], cached[row["id"]]))

    missing = [row for row in rows if row["id"] not in cached]
    new_texts = [text for text, made_from in zip(extra_texts, extra_prints) if made_from not in extra_cached]
    done = {}
    while missing and ahead:
        progress(f"Reading abstracts: {len(missing)}")
        done |= ahead.pop(0).result()
    for row in [row for row in missing if paper_text(row) in done]:
        save(row, done[paper_text(row)])
        missing.remove(row)
    conn.commit()
    if model_name == TFIDF or missing or new_texts:
        model = load_model(model_name, progress) if model_name != TFIDF else ImportError("word matching was chosen")
        if isinstance(model, Exception):
            note_method(conn, f"{TFIDF} ({model})"[:300])
            return None, None, TFIDF
    note_method(conn, model_name)

    missing.sort(key=lambda row: len(row["abstract"]))      # texts of like length together leave less padding to compute
    for i in range(0, len(missing), 64):
        progress(f"Reading abstracts: {i} of {len(missing)}")
        batch = missing[i:i + 64]
        for row, vector in zip(batch, encode(model, [paper_text(row) for row in batch])):
            save(row, vector)
        conn.commit()
    if new_texts:
        for text, vector in zip(new_texts, encode(model, new_texts)):
            extra_cached[fingerprint(model_name, text)] = shrink(vector)
            conn.execute("INSERT OR REPLACE INTO described VALUES (?,?)", (fingerprint(model_name, text), shrink(vector)))
    return (restore([cached[row["id"]] for row in rows]),
            restore([extra_cached[made_from] for made_from in extra_prints]) if extra_texts else None, model_name)


WORD = re.compile(r"\b\w\w+\b")
MOST_WORDS = 100_000
numbered = {}       # word or two-word phrase -> its number, in order of first use
counted = {}        # text -> the numbers of its words. Splitting abstracts is slow, and they rarely change
counting = threading.Lock()


def split_words(text):
    from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS
    if text not in counted:
        words = [word for word in WORD.findall(text.lower()) if word not in ENGLISH_STOP_WORDS]
        phrases = [f"{first} {second}" for first, second in zip(words, words[1:])]
        counted[text] = np.array([numbered.setdefault(word, len(numbered)) for word in words + phrases], dtype=np.int64)
    return counted[text]


def tfidf(texts):
    """(one row per text, the words the columns stand for, a function that gives such rows for other texts).

    Same weights as scikit-learn's TfidfVectorizer with sublinear_tf, English stop words, two-word phrases and only
    words found in at least two texts.
    """
    def count(some):
        with counting:
            found = [split_words(text) for text in some]
        rows = np.repeat(np.arange(len(found)), [len(words) for words in found])
        columns = np.concatenate(found)
        return sparse.csr_matrix((np.ones(len(rows)), (rows, columns)), shape=(len(found), max(len(numbered), 1)))

    counts = count(texts)
    in_texts = np.bincount(counts.indices, minlength=counts.shape[1])
    kept = np.flatnonzero(in_texts >= (2 if len(texts) > 50 else 1))
    if len(kept) > MOST_WORDS:
        often = np.asarray(counts.sum(axis=0)).ravel()[kept]
        kept = kept[np.argsort(-often, kind="stable")[:MOST_WORDS]]
    words = list(numbered)
    names = np.array([words[i] for i in kept], dtype=object)
    order = np.argsort(names, kind="stable")                    # by name, so the order does not depend on what came first
    kept, names = kept[order], names[order]
    rare = np.log((1 + len(texts)) / (1 + in_texts[kept])) + 1

    def weigh(counts):
        weights = counts[:, kept].tocsr()
        weights.sort_indices()
        weights.data = (1 + np.log(weights.data)) * rare[weights.indices]
        each = np.repeat(np.arange(weights.shape[0]), np.diff(weights.indptr))
        weights.data /= np.sqrt(np.bincount(each, weights.data ** 2, minlength=weights.shape[0]))[each]
        return weights

    return weigh(counts), names, lambda others: weigh(count(others))
