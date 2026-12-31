# paperfeed

A vibe-coded local web app that collects new papers from PubMed and bioRxiv and ranks them by what you have picked before.

## Install

Requires Python 3.10 or later.

```
git clone <this repository>
cd paperfeed
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[model]"
paperfeed
```

The app opens at http://127.0.0.1:8765. Keep the terminal open while you use it.

`[model]` installs PyTorch and downloads a 440 MB language model at the first update. Without it (`pip install -e .`), papers are ranked by word matching, which is less accurate.

## Set up

1. In **Settings > Sources**, choose journals and bioRxiv categories.
2. In **Settings > Topic tabs**, create a tab for each subject and describe it in a few sentences.
3. In **Ratings**, add 10 to 30 papers you like to each tab, from Zotero, DOIs or a file. The ranking depends mostly on these.
4. Click **Update**. The first update takes several minutes.

To import from Zotero, open Zotero's settings and turn on *Advanced > Allow other applications on this computer to communicate with Zotero*.

To follow specific people, add a tab in **Settings > Author tabs**. It lists all their new papers, from any journal, unranked.

## Use

Rate papers in the feed to improve the ranking:

- **Plus:** pick. Show more like this in this tab.
- **Minus:** reject. Show fewer like this in this tab.
- **Cross:** hide the paper from this tab. Does not affect the ranking.
- **Bookmark:** add to the Saved page, where you can send papers to Zotero.

To rate a paper in several tabs, open its abstract. Cmd+Z or Ctrl+Z undoes the last rating.

Scores run from 0 to 100, and a typical pick scores about 75. If a tab shows too many or too few papers, change its cutoff under **Stats**. Click **Re-rank** after changing a tab's description or filters, or importing papers.

The app updates when you open it if the last update was more than 12 hours ago. `paperfeed update` updates without opening it.

If a paper you expected is missing, look it up on the **Seek** page. If a source fails, see **Settings > Sources**.

## Your data

Papers, ratings and settings are stored in `~/paperfeed-data`, or in the folder set by `PAPERFEED_DATA`. Back it up, because ratings cannot be recovered.

The app sends PubMed, bioRxiv, Crossref and OpenAlex only what it needs to find papers: your journals, searches, followed authors, paper DOIs, and your email address if you enter one.
