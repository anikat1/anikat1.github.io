#!/usr/bin/env python3
"""Keep publication.html in step with a Google Scholar profile.

Commands
  check     Fetch the Scholar profile and list publications that are not on the
            page yet. Changes nothing.
  apply     Insert those publications into the page (newest first, in the
            matching section) and record them in state.json.
  baseline  Record everything currently on Scholar as seen, without touching
            the page, so only papers that appear later are proposed.
  ignore    Never propose the given Scholar citation IDs again.

Where the Scholar data comes from (--provider)
  serpapi   SerpApi's Google Scholar Author API. Needs SERPAPI_KEY. Works from
            GitHub Actions; the free plan (250 searches/month) is plenty.
  direct    The public Scholar profile page. Free, but Scholar often answers
            cloud machines with a CAPTCHA; usually fine from a home connection.
  auto      serpapi when SERPAPI_KEY is set, otherwise direct (default).
  --from-json FILE uses articles saved earlier (see --save-json); no network.

Only the Python standard library is used.
Exit codes: 0 ok, 2 setup problem (config, page layout), 3 could not fetch.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import html
import json
import os
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_REPO = HERE.parent.parent
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
CATEGORIES = ("conference", "workshop", "preprint", "dissertation")


class SetupError(Exception):
    """Config or page layout problem (exit 2)."""


class FetchError(Exception):
    """Scholar or SerpApi could not be read (exit 3)."""


# --------------------------------------------------------------------------
# text helpers
# --------------------------------------------------------------------------
def strip_tags(s: str) -> str:
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", html.unescape(s or ""))
    s = s.encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def year_of(*values) -> int | None:
    for v in values:
        m = re.search(r"\b(19|20)\d{2}\b", str(v or ""))
        if m:
            return int(m.group(0))
    return None


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def http_get(url: str, *, scholar: bool = False) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            final = r.geturl()
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        if scholar and e.code in (403, 429, 503):
            raise FetchError(f"Google Scholar refused the request (HTTP {e.code}). "
                             "It does this to cloud machines; use --provider serpapi "
                             "with SERPAPI_KEY, or run from a home connection.") from e
        raise FetchError(f"HTTP {e.code} for {redact(url)}: {detail}") from e
    except urllib.error.URLError as e:
        raise FetchError(f"Could not reach {urllib.parse.urlsplit(url).netloc}: {e.reason}") from e
    if scholar and ("/sorry/" in final or "gs_captcha" in body or "unusual traffic" in body.lower()):
        raise FetchError("Google Scholar answered with a CAPTCHA. Use --provider serpapi "
                         "with SERPAPI_KEY, or run from a home connection.")
    return body


def redact(url: str) -> str:
    return re.sub(r"(api_key=)[^&]+", r"\1***", url)


# --------------------------------------------------------------------------
# providers -> normalized articles
#   {citation_id, title, authors, venue, year, link, pdf_link, source}
# --------------------------------------------------------------------------
def scholar_view_url(scholar_id: str, cid: str) -> str:
    return ("https://scholar.google.com/citations?view_op=view_citation&hl=en&user="
            f"{scholar_id}&citation_for_view={urllib.parse.quote(cid, safe=':')}")


def serpapi_call(params: dict, key: str) -> dict:
    q = urllib.parse.urlencode({**params, "engine": "google_scholar_author",
                                "hl": "en", "api_key": key})
    data = json.loads(http_get("https://serpapi.com/search.json?" + q))
    if data.get("error"):
        raise FetchError(f"SerpApi: {data['error']}")
    return data


def serpapi_list(scholar_id: str, key: str, max_pages: int = 3) -> list[dict]:
    out, start = [], 0
    for _ in range(max_pages):
        data = serpapi_call({"author_id": scholar_id, "sort": "pubdate",
                             "num": 100, "start": start}, key)
        arts = data.get("articles") or []
        for a in arts:
            cid = a.get("citation_id") or ""
            out.append({
                "citation_id": cid,
                "title": (a.get("title") or "").strip(),
                "authors": (a.get("authors") or "").strip(),
                "venue": (a.get("publication") or "").strip(),
                "year": year_of(a.get("year"), a.get("publication")),
                "link": scholar_view_url(scholar_id, cid) if cid else a.get("link", ""),
                "pdf_link": "",
                "source": "serpapi",
            })
        if len(arts) < 100:
            break
        start += 100
    return out


def serpapi_detail(scholar_id: str, cid: str, key: str) -> dict:
    c = serpapi_call({"author_id": scholar_id, "view_op": "view_citation",
                      "citation_id": cid}, key).get("citation") or {}
    pdf = ""
    for r in c.get("resources") or []:
        if (r.get("file_format") or "").upper() == "PDF" and r.get("link"):
            pdf = r["link"]
            break
    venue = next((c.get(k) for k in ("conference", "journal", "book", "source") if c.get(k)), "")
    return {"authors": c.get("authors") or "", "venue": venue or "",
            "year": year_of(c.get("publication_date")), "link": c.get("link") or "",
            "pdf_link": pdf, "title": c.get("title") or ""}


ROW_RE = re.compile(r'<tr\b[^>]*class="[^"]*\bgsc_a_tr\b[^"]*"[^>]*>(.*?)</tr>', re.S | re.I)
TITLE_RE = re.compile(r'<a\b([^>]*\bclass="[^"]*\bgsc_a_at\b[^"]*"[^>]*)>(.*?)</a>', re.S | re.I)
GRAY_RE = re.compile(r'<div\b[^>]*class="[^"]*\bgs_gray\b[^"]*"[^>]*>(.*?)</div>', re.S | re.I)
YEAR_RE = re.compile(r'<span\b[^>]*class="[^"]*\bgsc_a_h\b[^"]*"[^>]*>\s*(\d{4})\s*</span>', re.I)


def attr(attrs: str, name: str) -> str:
    m = re.search(rf'\b{name}="([^"]*)"', attrs)
    return html.unescape(m.group(1)) if m else ""


def parse_profile_html(page: str, scholar_id: str) -> list[dict]:
    out = []
    for row in ROW_RE.findall(page):
        t = TITLE_RE.search(row)
        if not t:
            continue
        href = attr(t.group(1), "data-href") or attr(t.group(1), "href")
        cid = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query).get("citation_for_view", [""])[0]
        grays = [strip_tags(re.sub(r'<span\b[^>]*class="[^"]*\bgs_oph\b[^"]*"[^>]*>.*?</span>', "", g, flags=re.S))
                 for g in GRAY_RE.findall(row)]
        ym = YEAR_RE.search(row)
        out.append({
            "citation_id": cid,
            "title": strip_tags(t.group(2)),
            "authors": grays[0] if grays else "",
            "venue": grays[1] if len(grays) > 1 else "",
            "year": int(ym.group(1)) if ym else year_of(grays[1] if len(grays) > 1 else ""),
            "link": scholar_view_url(scholar_id, cid) if cid else "",
            "pdf_link": "",
            "source": "direct",
        })
    return out


def direct_list(scholar_id: str, max_pages: int = 3) -> list[dict]:
    out = []
    for page_no in range(max_pages):
        url = ("https://scholar.google.com/citations?hl=en&sortby=pubdate&pagesize=100"
               f"&cstart={page_no * 100}&user={urllib.parse.quote(scholar_id)}")
        page = http_get(url, scholar=True)
        if page_no == 0 and "gsc_a_t" not in page and "gsc_prf" not in page:
            raise FetchError("The Scholar profile page did not look like a profile "
                             "(layout change or block). Check the scholar_id.")
        rows = parse_profile_html(page, scholar_id)
        out.extend(rows)
        if len(rows) < 100:
            break
        time.sleep(random.uniform(3, 6))
    return out


FIELD_RE = re.compile(r'<div class="gsc_oci_field">(.*?)</div>\s*<div class="gsc_oci_value"[^>]*>(.*?)</div>', re.S)


def direct_detail(scholar_id: str, cid: str) -> dict:
    page = http_get(scholar_view_url(scholar_id, cid), scholar=True)
    fields = {strip_tags(k).lower(): strip_tags(v) for k, v in FIELD_RE.findall(page)}
    link = ""
    m = re.search(r'<a\b([^>]*\bclass="gsc_oci_title_link"[^>]*)>', page)
    if m:
        link = attr(m.group(1), "href")
    pdf = ""
    m = re.search(r'<div class="gsc_oci_title_ggi">.*?<a\b[^>]*href="([^"]+)"', page, re.S)
    if m:
        pdf = html.unescape(m.group(1))
    venue = next((fields[k] for k in ("conference", "journal", "book", "source") if fields.get(k)), "")
    return {"authors": fields.get("authors", ""), "venue": venue,
            "year": year_of(fields.get("publication date")), "link": link,
            "pdf_link": pdf, "title": ""}


# --------------------------------------------------------------------------
# config / state
# --------------------------------------------------------------------------
def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SetupError(f"{path} is not valid JSON: {e}") from e


def save_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# page matching, classification, formatting
# --------------------------------------------------------------------------
STOPWORDS = set("a an and the of for in on to with via through using from by at as is are its into "
                "towards toward case study".split())


def content_words(s: str) -> set[str]:
    def stem(w: str) -> str:
        return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
    return {stem(w) for w in norm(s).split() if w not in STOPWORDS}


class Page:
    def __init__(self, text: str):
        self.html = text
        self.norm = norm(strip_tags(text))
        self.raw_items = [strip_tags(re.split(r"</li>|</ul>|</ol>", chunk, maxsplit=1)[0])
                          for chunk in re.split(r"<li\b", text, flags=re.I)[1:]]
        self.items = [(norm(r), content_words(r), r) for r in self.raw_items]

    def match(self, art: dict) -> tuple[str, str]:
        """('yes'|'maybe'|'no', closest existing entry for 'maybe')."""
        if art.get("citation_id") and f"scholar-sync:{art['citation_id']}" in self.html:
            return "yes", ""
        title = art.get("title", "")
        t = norm(title)
        if len(t) < 12:
            return "no", ""
        if t in self.norm:
            return "yes", ""
        words = content_words(title)
        named = re.match(r"\s*([^:]{4,30}):", title)          # "DeepCOVID: ...", "MatPhase: ..."
        name = norm(named.group(1)) if named else ""
        best, best_item = 0.0, ""
        for item_norm, item_words, raw in self.items:
            m = difflib.SequenceMatcher(None, t, item_norm, autojunk=False).find_longest_match(
                0, len(t), 0, len(item_norm))
            if m.size >= 0.85 * len(t):
                return "yes", ""
            overlap = len(words & item_words) / len(words) if words else 0.0
            if len(words) >= 4 and overlap >= 0.9:
                return "yes", ""
            if name and len(name) >= 4 and name in item_norm and overlap >= 0.5:
                return "yes", ""
            if overlap > best:
                best, best_item = overlap, raw
        if len(words) >= 4 and best >= 0.7:
            return "maybe", best_item[:140]
        return "no", ""


def classify(art: dict, cfg: dict) -> tuple[str, str]:
    v = (art.get("venue") or "").lower()
    title = (art.get("title") or "").lower()
    rules = cfg["patterns"]
    for p in rules["skip"]:
        for venue in (v, (art.get("list_venue") or "").lower()):
            if p.lower() in venue:
                return "skip", f"looks like '{p}'"
        if p.lower() in ("poster", "abstract") and p.lower() in title:
            return "skip", f"looks like '{p}'"
    for cat in ("dissertation", "workshop", "preprint"):
        if any(p.lower() in v for p in rules[cat]):
            return cat, ""
    if not v.strip():
        return "preprint", "no venue on Scholar"
    return "conference", ""


def is_self(name: str, cfg: dict) -> bool:
    toks = norm(name).split()
    if not toks:
        return False
    me = cfg["me"]
    return toks[-1] == norm(me["last_name"]) and toks[0][0] == norm(me["first_name"])[0]


def fmt_authors(authors: str, cfg: dict) -> str:
    raw = authors.strip()
    etal = raw.endswith("...") or raw.endswith("…")
    names = [n.strip() for n in re.sub(r"(\.\.\.|…)$", "", raw).split(",") if n.strip()]
    if len(names) == 1 and " and " in names[0]:
        names = [n.strip() for n in names[0].split(" and ")]
    parts = []
    for n in names:
        parts.append(f"<b>{html.escape(cfg['me']['display'])}</b>" if is_self(n, cfg) else html.escape(n))
    if etal:
        parts.append("et al.")
    return ", ".join(parts)


def short_venue(venue: str, year: int | None, cfg: dict) -> str:
    v = re.sub(r"\s+", " ", venue).strip().rstrip(".,")
    v = re.sub(r",?\s*(19|20)\d{2}$", "", v).strip()                    # trailing year
    v = re.sub(r"(,\s*)?\b\d+\s*(\(\d+\))?\s*,\s*[\d\-–e]+$", "", v).strip()  # volume(issue), pages
    v = re.sub(r",\s*[\d\-–]+$", "", v).strip()                          # pages only
    v = re.sub(r"^(19|20)\d{2}\s+", "", v)                               # leading year
    low = v.lower()
    if "workshop" not in low:
        for pattern, short in cfg["venue_aliases"].items():
            if pattern.lower() in low:
                v = short
                break
        else:
            m = re.search(r"\(([A-Za-z][A-Za-z0-9&\- ]{1,24})\)", v)
            if m:
                org = "IEEE " if "ieee" in low else "ACM " if "acm" in low else ""
                v = f"{org}{m.group(1).strip()}"
    if year and str(year) not in v:
        v = f"{v} {year}".strip()
    return v


def entry_html(art: dict, cfg: dict) -> str:
    authors = fmt_authors(art.get("authors", ""), cfg) or "Unknown authors"
    title = html.escape(art["title"].strip().rstrip("."), quote=False)
    venue = html.escape(short_venue(art.get("venue", ""), art.get("year"), cfg), quote=False)
    if art.get("pdf_link") or (art.get("link") and "scholar.google." not in art["link"]):
        link, label = art.get("pdf_link") or art["link"], "[pdf]"
    else:
        link, label = art.get("link", ""), "[scholar]"
    a = f' <a href="{html.escape(link)}">{label}</a>' if link else ""
    tail = f"{venue}." if venue else ""
    return f"<li> {authors}. {title}. {tail}{a} <!-- scholar-sync:{art.get('citation_id', '')} --></li>"


H2_RE = re.compile(r"<h2\b[^>]*>(.*?)</h2>", re.S | re.I)
LIST_RE = re.compile(r"<(ul|ol)\b[^>]*>", re.I)


def last_year(text: str) -> int | None:
    years = re.findall(r"\b(?:19|20)\d{2}\b", text)
    return int(years[-1]) if years else None


def insert_entries(page_html: str, by_cat: dict[str, list[tuple[int | None, str]]], cfg: dict) -> str:
    """Insert each (year, html) entry into its section, keeping newest-first order:
    before the first existing item from the same year or earlier."""
    for cat, entries in by_cat.items():
        if not entries:
            continue
        key = norm(cfg["sections"][cat])
        heading = next((m for m in H2_RE.finditer(page_html) if key in norm(strip_tags(m.group(1)))), None)
        if not heading:
            raise SetupError(f"No <h2> containing '{cfg['sections'][cat]}' in the page "
                             "(edit 'sections' in config.json).")
        for year, entry in sorted(entries, key=lambda e: e[0] or 0, reverse=True):
            lst = LIST_RE.search(page_html, heading.end())
            nxt = H2_RE.search(page_html, heading.end())
            if not lst or (nxt and nxt.start() < lst.start()):
                raise SetupError(f"No <ul>/<ol> after the '{cfg['sections'][cat]}' heading.")
            close = re.compile(rf"</{lst.group(1)}\s*>", re.I).search(page_html, lst.end())
            end = close.start() if close else len(page_html)
            starts = [m.start() for m in re.finditer(r"<li\b", page_html[lst.end():end], re.I)]
            starts = [lst.end() + s for s in starts]
            indent = "        "
            if starts:
                line_start = page_html.rfind("\n", 0, starts[0]) + 1
                indent = re.match(r"[ \t]*", page_html[line_start:starts[0]]).group(0)
            target = end
            for i, s in enumerate(starts):
                item_end = starts[i + 1] if i + 1 < len(starts) else end
                y = last_year(strip_tags(page_html[s:item_end]))
                if year and y and y <= year:
                    target = s
                    break
            line_start = page_html.rfind("\n", 0, target) + 1
            if page_html[line_start:target].strip():      # list item shares a line with other markup
                page_html = page_html[:target] + f"\n{indent}{entry}\n\n{indent}" + page_html[target:]
            else:
                page_html = page_html[:line_start] + f"{indent}{entry}\n\n" + page_html[line_start:]
    return page_html


# --------------------------------------------------------------------------
# main flow
# --------------------------------------------------------------------------
def fetch(args, cfg) -> tuple[list[dict], str]:
    if args.from_json:
        data = load_json(Path(args.from_json), None)
        if data is None:
            raise SetupError(f"{args.from_json} not found")
        arts = data["articles"] if isinstance(data, dict) else data
        return arts, "file"
    key = os.environ.get("SERPAPI_KEY", "").strip()
    provider = args.provider
    if provider == "auto":
        provider = "serpapi" if key else "direct"
    if provider == "serpapi":
        if not key:
            raise SetupError("SERPAPI_KEY is not set.")
        return serpapi_list(cfg["scholar_id"], key), provider
    return direct_list(cfg["scholar_id"]), provider


def enrich(arts: list[dict], provider: str, cfg: dict, log) -> None:
    """Fill full author lists, venue and real links for the new papers only."""
    if provider not in ("serpapi", "direct"):
        return
    key = os.environ.get("SERPAPI_KEY", "").strip()
    for i, a in enumerate(arts[: cfg.get("max_detail_lookups", 12)]):
        if not a.get("citation_id"):
            continue
        try:
            d = (serpapi_detail(cfg["scholar_id"], a["citation_id"], key) if provider == "serpapi"
                 else direct_detail(cfg["scholar_id"], a["citation_id"]))
        except FetchError as e:
            log(f"  detail lookup failed for '{a['title'][:60]}': {e}")
            continue
        for k in ("authors", "venue", "link", "pdf_link"):
            if d.get(k):
                a[k] = d[k]
        a["year"] = a.get("year") or d.get("year")
        if provider == "direct" and i + 1 < len(arts):
            time.sleep(random.uniform(3, 6))


def run(args) -> int:
    repo = Path(args.repo).resolve() if args.repo else DEFAULT_REPO
    cfg_path, state_path = HERE / "config.json", HERE / "state.json"
    if args.config:
        cfg_path = Path(args.config)
    if args.state:
        state_path = Path(args.state)
    cfg = load_json(cfg_path, None)
    if not cfg:
        raise SetupError(f"Missing {cfg_path}")
    state = load_json(state_path, {"version": 1, "seen": {}})
    seen = state.setdefault("seen", {})
    log = (lambda m: print(m, file=sys.stderr)) if args.json else print

    if args.command == "ignore":
        if not args.ids:
            raise SetupError("Give one or more Scholar citation IDs to ignore.")
        for cid in args.ids:
            seen[cid] = {**seen.get(cid, {}), "status": "ignored", "date": today()}
        save_json(state_path, state)
        log(f"Ignoring {len(args.ids)} item(s) from now on.")
        return 0

    page_path = repo / cfg["page"]
    if not page_path.exists():
        raise SetupError(f"Page not found: {page_path}")
    page = Page(page_path.read_text(encoding="utf-8"))

    arts, provider = fetch(args, cfg)
    if args.save_json:
        save_json(Path(args.save_json), {"fetched": now(), "provider": provider,
                                         "scholar_id": cfg["scholar_id"], "articles": arts})
    if not arts:
        raise FetchError("Scholar returned no publications; refusing to continue.")
    log(f"Scholar ({provider}): {len(arts)} publications.")

    min_year = cfg.get("min_year")
    on_page, new, already = [], [], []
    for a in arts:
        cid = a.get("citation_id") or ("title:" + norm(a["title"])[:80])
        a["citation_id"] = cid
        a["list_venue"] = a.get("list_venue") or a.get("venue", "")
        status, closest = page.match(a)
        if status == "yes":
            on_page.append(a)
        elif cid in seen:
            already.append(a)
        elif min_year and a.get("year") and a["year"] < min_year:
            already.append(a)
        else:
            a["maybe_dup"] = closest
            new.append(a)

    if args.command == "baseline":
        for a in arts:
            seen.setdefault(a["citation_id"], {"title": a["title"], "status": "baseline", "date": today()})
        state["last_run"] = now()
        save_json(state_path, state)
        log(f"Baseline saved: {len(arts)} Scholar items marked as seen; page unchanged.")
        return 0

    if args.only:
        wanted = set(args.only)
        new = [a for a in new if a["citation_id"] in wanted]

    # Reports, posters etc. are set aside before any detail lookup (saves API calls).
    keep, skipped = [], []
    for a in new:
        cat, why = classify(a, cfg)
        a["section"], a["note"] = cat, why
        (skipped if cat == "skip" else keep).append(a)
    if args.command == "apply" and keep:
        enrich(keep, provider, cfg, log)

    plan = {c: [] for c in CATEGORIES}
    for a in sorted(keep, key=lambda x: (x.get("year") or 0), reverse=True):
        cat, why = classify(a, cfg)          # detail venue can be more precise
        notes = [n for n in (why, f"may already be on the page as: \"{a['maybe_dup']}\"" if a.get("maybe_dup") else "") if n]
        a["section"], a["note"] = cat, "; ".join(notes)
        (skipped if cat == "skip" else plan[cat]).append(a)

    report = make_report(plan, skipped, on_page, provider, args.command, cfg)
    changed = False
    if args.command == "apply":
        by_cat = {c: [(a.get("year"), entry_html(a, cfg)) for a in items] for c, items in plan.items()}
        if any(by_cat.values()):
            page_path.write_text(insert_entries(page.html, by_cat, cfg), encoding="utf-8")
            changed = True
        for a in on_page:
            seen.setdefault(a["citation_id"], {"title": a["title"], "status": "on_page", "date": today()})
        for items in plan.values():
            for a in items:
                seen[a["citation_id"]] = {"title": a["title"], "status": "added", "date": today()}
        for a in skipped:
            seen[a["citation_id"]] = {"title": a["title"], "status": "skipped", "reason": a["note"], "date": today()}
        state["last_run"] = now()
        save_json(state_path, state)

    if args.report:
        Path(args.report).write_text(report, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(report + "\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")
            f.write(f"added={sum(len(v) for v in plan.values())}\n")
    if args.json:
        print(json.dumps({"provider": provider, "changed": changed,
                          "new": [dict(a, html=entry_html(a, cfg)) for v in plan.values() for a in v],
                          "skipped": skipped, "on_page": len(on_page)}, indent=2, ensure_ascii=False))
    else:
        print(report)
    return 0


def make_report(plan, skipped, on_page, provider, command, cfg) -> str:
    total = sum(len(v) for v in plan.values())
    verb = "Added" if command == "apply" else "Would add"
    lines = [f"## Google Scholar sync ({today()})", "",
             f"Source: {provider}. Already on the page: {len(on_page)}.", ""]
    if total:
        lines.append(f"**{verb} {total} publication(s)** to `{cfg['page']}`:")
        for cat in CATEGORIES:
            for a in plan[cat]:
                note = f" — ⚠ {a['note']}" if a.get("note") else ""
                venue = short_venue(a.get("venue", ""), a.get("year"), cfg) or "no venue"
                lines.append(f"- [{cfg['sections'][cat]}] {a['title']} — {venue}{note} `{a['citation_id']}`")
        lines += ["", "Before merging: check the venue wording, the section, the link, "
                  "and add [code]/[slides] links if you have them."]
    else:
        lines.append("No new publications to add.")
    if skipped:
        lines += ["", "Not added (reports, posters, abstracts, etc.); add by hand if you want them:"]
        lines += [f"- {a['title']} — {a.get('list_venue') or a.get('venue') or 'no venue'} "
                  f"({a['note']}) `{a['citation_id']}`" for a in skipped]
    return "\n".join(lines) + "\n"


def today() -> str:
    return dt.date.today().isoformat()


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["check", "apply", "baseline", "ignore"])
    p.add_argument("ids", nargs="*", help="citation IDs (for ignore)")
    p.add_argument("--provider", choices=["auto", "serpapi", "direct"], default="auto")
    p.add_argument("--from-json", help="read articles from this file instead of Scholar")
    p.add_argument("--save-json", help="also save the fetched articles to this file")
    p.add_argument("--only", nargs="+", help="apply only these citation IDs")
    p.add_argument("--report", help="write the markdown summary here")
    p.add_argument("--json", action="store_true", help="print machine-readable output")
    p.add_argument("--repo", help="repo root (default: two levels above this script)")
    p.add_argument("--config", help=argparse.SUPPRESS)
    p.add_argument("--state", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    try:
        return run(args)
    except SetupError as e:
        print(f"Setup problem: {e}", file=sys.stderr)
        return 2
    except FetchError as e:
        print(f"Could not read Google Scholar: {e}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
