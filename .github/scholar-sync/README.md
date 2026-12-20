# Google Scholar → publication.html

On the 1st of every month, `.github/workflows/scholar-sync.yml` checks the Google Scholar
profile in `config.json`. If a paper is on Scholar but not on
`publication.html`, it adds it to the right section on a branch and opens a
pull request named "New publications from Google Scholar". The live site only
changes when that pull request is merged.

## One-time setup

1. Get a free SerpApi key (https://serpapi.com, free plan: 250 searches a
   month; a monthly run uses about one search plus one per new paper).
2. In the GitHub repo: Settings → Secrets and variables → Actions → New
   repository secret. Name `SERPAPI_KEY`, value: the key.
3. Settings → Actions → General → Workflow permissions: tick
   "Allow GitHub Actions to create and approve pull requests".
4. Actions tab → "Google Scholar sync" → Run workflow, to try it now.

Without the key the job tries Google Scholar directly, which Scholar usually
blocks from GitHub's machines.

## Files

- `sync.py`: the script (Python standard library only).
- `config.json`: Scholar ID, section headings on the page, short venue names,
  what to skip (technical reports, posters, abstracts...), oldest year.
- `state.json`: created on the first run; remembers what was already handled
  so a paper you removed or rejected is not proposed again.

## Running it by hand

From the repo root:

    python3 .github/scholar-sync/sync.py check            # list what is missing; changes nothing
    python3 .github/scholar-sync/sync.py apply            # add it to publication.html
    python3 .github/scholar-sync/sync.py ignore <citation_id>   # never propose that paper
    python3 .github/scholar-sync/sync.py baseline         # only propose papers that appear from now on

Prefix with `SERPAPI_KEY=...` to use SerpApi. `--from-json FILE` reads a saved
list instead of fetching (see `--help`).

## Before merging a sync pull request

Check each new line: section, venue wording (e.g. "IEEE BigData 2024"), the
link, and full author names. Add `[code]` or `[slides]` links if you have
them. Lines marked "may already be on the page" may be duplicates of an
existing entry with a different title.
