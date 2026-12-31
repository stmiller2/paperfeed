"""What the ranking knows about a paper, as numbers. The same for every tab, and made before any rating is looked at.

Each paper is described in up to five parts, each a row of length 1, or of zeros where there is nothing to go by:
- meaning: what the text model makes of the title and abstract
- distinctive: the same, with what most papers have in common played down (see adjust)
- words: the wording, condensed to TOPICS patterns of words that occur together. Catches names the text model blurs
- references: the works it cites, condensed the same way, so papers that cite the same literature are close even without
  a reference in common. Many new papers have no reference list yet, and are then described by their text alone
- paper_type: what sort of paper it is, whatever its subject: a new method, software, an evaluation, a resource (see cues)

Without the text model there is no meaning or distinctive part, and the paper type is learned from the words.
"""
import os
import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import numpy as np
from scipy import linalg, optimize, sparse, special


TOPICS = 200                # numbers that describe a paper's wording, and its references
SHRINK = 0.8                # how far adjust() holds back; 1 only centres the vectors
LEARN_FROM = 3000           # papers from which the paper types are learned

# Phrases that tell what an abstract offers, looked for in lower case with hyphens as spaces; a space in front means the
# start of a word. They only label papers roughly: a classifier per type then learns from the vectors what such papers have
# in common, so a paper that uses none of the phrases is recognised too. Keep these free of any subject.
CUES = {
    "software": ["github", "open source", "freely available", " python ", " r package", " web server", " webserver", " web based", " command line", " user friendly", " software "],
    "machine learning": ["deep learning", "machine learning", "neural network", "language model", "transformer", "foundation model"],
    "laboratory technique": ["high throughput", "multiplex", "scalable", "microfluidic", "fluorescen", "biosensor", " probe ", " probes ", "reporter", " low cost", "sensitivity"],
    "evaluation": ["benchmark", "systematically evaluat", "systematically compar", "systematically assess", "systematic evaluat", "systematic compar", "systematic assess",
                   " we evaluate ", " we compare ", " we assess ", "reproducib", "replicab", "pitfall", "overestimat", "leakage", " bias ", " biases ", " biased "],
    "resource": [" database ", " atlas ", " resource ", " dataset ", "catalog", "repository", "compendium"],
    "theory": ["mathematical model", " we derive", " simulation ", " simulations ", "theoretical", "dynamical", "stochastic", "kinetic model", " analytical", "agent based", "differential equation"],
    "review": ["this review", " we review", "perspective", " we discuss", "recent advances", " here we outline"],
}
NEW_METHOD = re.compile(        # "here we present a ... method"
    r"\b(?:we|here|this (?:study|work|paper|article))\b[^.]{0,60}\b(?:develop|present|introduc|describ|establish|engineer|propos|devis|design)\w*\b"
    r"[^.]{0,90}\b(?:method|platform|assay|tool|toolkit|toolbox|workflow|protocol|pipeline|framework|software|package|technique|sensor|indicator|probe|"
    r"reporter|strategy|system)s?\b", re.I)
NOT_WORDS = re.compile(r"\W+")
TYPES = len(CUES) + 1


@lru_cache(maxsize=None)          # looking takes seconds for a whole archive, and abstracts rarely change
def cues(text):
    """Whether a text has the phrases of each type."""
    plain = " " + NOT_WORDS.sub(" ", text.lower()) + " "
    return [bool(NEW_METHOD.search(text)), *(any(phrase in plain for phrase in phrases) for phrases in CUES.values())]


def unit(rows):
    """The rows scaled to length 1. Rows of zeros stay as they are."""
    return (rows / np.maximum(np.linalg.norm(rows, axis=1, keepdims=True), 1e-12)).astype(np.float32)


def adjust(vectors, pool):
    """Plays down directions along which all papers vary (shrunken whitening), so what is distinctive counts for more.

    Returns the adjusted rows and a function that does the same to other rows.
    """
    centre = vectors[pool].mean(axis=0) if len(pool) else np.zeros(vectors.shape[1], dtype=vectors.dtype)
    sample = vectors[pool] - centre
    size = vectors.shape[1]
    covariance = sample.T @ sample / max(len(pool) - 1, 1)
    covariance = (1 - SHRINK) * covariance + (SHRINK * np.trace(covariance) / size + 1e-12) * np.eye(size, dtype=covariance.dtype)
    # Any square root of the inverse will do, as only angles between papers are used later. Cholesky is the fastest.
    root = np.linalg.cholesky(covariance)
    apply = lambda rows: unit(linalg.solve_triangular(root, (rows - centre).T, lower=True, check_finite=False).T)
    return apply(vectors), apply


def condense(matrix, size=TOPICS):
    """The rows' positions along the `size` strongest patterns of columns that occur together.

    The same randomised method and result as scikit-learn's TruncatedSVD(size, random_state=0), over ten times faster
    because it never writes out a full matrix of columns, only of rows.
    """
    matrix, flipped = matrix.astype(np.float32), matrix.T.tocsr().astype(np.float32)
    size = min(size, min(matrix.shape) - 1)
    if size < 1:
        return np.zeros((matrix.shape[0], 1), dtype=np.float32)
    guess = np.random.RandomState(0).normal(size=(matrix.shape[0], size + 10)).astype(np.float32)
    cores = min(os.cpu_count() or 1, 8)
    with ThreadPoolExecutor(cores) as pool:

        def compare(columns):           # every row's similarity to every other, times these columns
            parts = [np.ascontiguousarray(part) for part in np.array_split(columns, cores, axis=1)]
            return np.hstack(list(pool.map(lambda part: matrix @ (flipped @ part), parts)))

        for _ in range(5):
            guess = linalg.lu(compare(guess), permute_l=True, check_finite=False)[0]
        guess = np.linalg.qr(guess)[0]
        moved = compare(guess)
    strength, directions = np.linalg.eigh((guess.T @ moved).astype(float))
    real = strength > strength.max() * 1e-7
    moved = moved @ (directions[:, real] / np.sqrt(strength[real])).astype(np.float32)
    directions = np.linalg.eigh((moved.T @ moved).astype(float))[1]
    return moved @ directions[:, ::-1][:, :size].astype(np.float32)


def condensed(matrix):
    """(the rows condensed and of length 1, a function that places other rows among them)"""
    places = condense(matrix)
    strength = np.maximum((places ** 2).sum(axis=0), 1e-12)
    return unit(places), lambda others: unit(np.asarray(others @ matrix.T @ (places / strength)))


def logistic(features, labels, weights, strictness, start=None):
    """Weighted logistic regression. Returns the coefficients, with the intercept last.

    Solved directly, because scikit-learn spends most of its time on checks and cannot start from an earlier solution.
    """
    hold = 1 / (strictness * weights.sum())
    signs, weights = np.where(labels > 0, 1.0, -1.0), weights / weights.sum()
    transposed = features.T

    def loss(values):
        margin = signs * (features @ values[:-1].astype(features.dtype) + values[-1])
        pull = -signs * weights * special.expit(-margin)
        gradient = np.r_[transposed @ pull.astype(features.dtype) + hold * values[:-1], pull.sum()]
        return weights @ np.logaddexp(0, -margin) + hold / 2 * values[:-1] @ values[:-1], gradient

    start = np.zeros(features.shape[1] + 1) if start is None else start
    return optimize.minimize(loss, start, jac=True, method="L-BFGS-B", options={"maxiter": 500, "gtol": 0.004 * hold, "ftol": 1e-10}).x


def decide(features, coefficients):
    return np.asarray(features @ coefficients[:-1].astype(features.dtype)).ravel() + coefficients[-1]


def paper_types(vectors, texts):
    """(how much each paper is a new method and of each type in CUES, a function that tells it of other papers)

    vectors: the part of the text the classifiers learn from, one row per text.
    """
    found = lambda texts: np.array([cues(text) for text in texts], dtype=float).reshape(len(texts), TYPES)
    hits = found(texts)
    learn = np.random.default_rng(0).permutation(len(texts))[:LEARN_FROM]
    learned = []
    for hit in hits[learn].T:
        both = 0 < hit.sum() < len(hit)
        weights = np.where(hit > 0, 0.5 / max(hit.sum(), 1), 0.5 / max((1 - hit).sum(), 1))
        learned.append(logistic(vectors[learn], hit, 200 * weights, 3) if both else np.zeros(vectors.shape[1] + 1))
    judge = lambda vectors: np.column_stack([decide(vectors, each) for each in learned])
    judged = judge(vectors)
    scales = [(each.mean(axis=0), each.std(axis=0) + 1e-9) for each in (judged, hits)]
    level = lambda values, scale: (values - scale[0]) / scale[1]
    blend = lambda judged, hits: unit(0.7 * level(judged, scales[0]) + 0.3 * level(hits, scales[1]))
    return blend(judged, hits), lambda vectors, texts: blend(judge(vectors), found(texts))


def reference_matrix(citations, ids):
    """(one row per paper over the works that at least two of them cite, a function that makes such rows for others).

    citations: (paper ids, numbers of the works cited), see ranking.read_citations. ids: the papers, sorted. Rarely cited
    works weigh more. Rows have length 1, or 0 without references.
    """
    papers, cited = citations
    position = np.minimum(np.searchsorted(ids, papers), len(ids) - 1)
    known = ids[position] == papers
    works, columns, times = np.unique(cited[known], return_inverse=True, return_counts=True)
    shared = np.flatnonzero(times > 1)
    works, times = works[shared], times[shared]
    if not len(works):
        return None, None
    value = np.log(1 + len(np.unique(papers[known])) / times)

    def rows(positions, cited, count):
        at = np.minimum(np.searchsorted(works, cited), len(works) - 1)
        kept = works[at] == cited
        at, positions = at[kept], positions[kept]
        length = np.sqrt(np.bincount(positions, value[at] ** 2, minlength=count))
        return sparse.csr_matrix((value[at] / length[positions], (positions, at)), shape=(count, len(works)))

    return rows(position[known], cited[known], len(ids)), rows
