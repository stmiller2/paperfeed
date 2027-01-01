# paperfeed

A vibe-coded local web app that collects new papers from PubMed and bioRxiv and ranks them based on your interests.

![The feed: new papers ranked for one topic, next to the papers picked for it](docs/feed.png)

Every new research article from the journals, bioRxiv categories, and PubMed searches you define are retrieved and converted to a numeric vector with the following mechanisms:
| Part       | Weight | Source                                                                                                                                                                                                       |
| ---------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Meaning    | 57%    | [PubMedBERT](https://huggingface.co/NeuML/pubmedbert-base-embeddings), a language model trained on PubMed, reads the title & abstract and places the paper in 768-dimensional space.                         |
| Wording    | 24%    | Words and phrases are weighted by rarity (TF-IDF) and reduced to 200 dimensions (picks up specific names that the language model can miss).                                                                  |
| References | 14%    | The works cited are reduced to 200 dimensions in the same way so papers that cite the same literature get similar vectors.                                                                                   |
| Paper type | 5%     | Separate classifiers, based on PubMedBERT embeddings and typical phrases, score how much the paper resembles a new method, software, ML, wet lab technique, evaluation, resource, theory, or review article. |

Embeddings of papers are sorted into your topic categories by fit using a logistic regression classifier, trained on your feedback (one for each topic). Papers that score at or above the tab's cutoff appear in the feed for you to rate +/- or save for later reading. After each rating, classifier is retrained to learn from your preferences.

![The Map: one circle per topic](docs/map.png)

*The Map shows each topic as a circle. The closer a paper is to the center, the higher it scores. Papers inside the circle are above the cutoff.*

## Install

Requires Python 3.10 or later.

```
git clone https://github.com/stmiller2/paperfeed
cd paperfeed
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[model]"
paperfeed
```

The app opens at http://127.0.0.1:8765

`[model]` installs PyTorch and downloads a 440 MB language model at the first update. Without it (`pip install -e .`), papers are ranked by word matching, which is less accurate.

### Run in the background (macOS)

```
paperfeed autostart
```

Run this once, in the same environment. paperfeed then starts when you log in and is always at http://127.0.0.1:8765, without a terminal. `paperfeed autostart --off` undoes it. After changing or updating the code, run `paperfeed restart`.

## Set up

1. In **Settings > Sources**, choose journals and bioRxiv categories.
2. In **Settings > Topic tabs**, create a tab for each of your interests and describe it in a few sentences (an LLM can be helpful for generating a comprehensive description). This is used to categorize papers more heavily at first, then as the category has more examples to work from, it matters less.
3. In **Ratings**, add 10 to 30 papers you like to each tab, from Zotero, DOIs or a file. The ranking depends mostly on these.
4. Click **Update**. The first update takes several minutes.

To import from Zotero, you'll first have to open Zotero's settings and turn on *Advanced > Allow other applications on this computer to communicate with Zotero*.

To follow specific people, add a tab in **Settings > Author tabs**. It lists all their new papers, from any journal, unranked.

## Use

As papers come in, rate them to improve the app's ability to find papers you like

- **+:** pick -- show more like this in this tab.
- **-:** reject -- show fewer like this in this tab.
- **X:** skip -- hide the paper from this tab without influencing the classifier (e.g., right topic, but not interesting to you)
- **Bookmark:** save -- adds to the Saved page, where you can send papers to Zotero.

Scores run from 0 to 100, and a typical pick scores about 75. If a tab shows too many or too few papers, change its cutoff under **Stats**. The best cutoff may vary depending on how broad your topic is. 

The app updates by itself when the last update was more than 12 hours ago. Run `paperfeed update` to update without opening it.

If a paper you expected is missing, look it up on the **Seek** page to see why and teach the app to find similar papers in the future.

## Data

Papers, ratings and settings are stored in `~/paperfeed-data`.

Once a week, the app backs up your settings, ratings, and saved and skipped papers to `~/paperfeed-data/backups`, and keeps the last 10 backups. To restore the latest one, stop the app and run `paperfeed restore`, or `paperfeed restore FILE` for another. The next update fetches the remaining papers again. `paperfeed backup` makes a backup right away.

The app sends PubMed, bioRxiv, Crossref, OpenAlex and doi.org only what it needs to find papers: your journals, searches, followed authors, paper DOIs, and your email address if you enter one (API politeness).
