#!/usr/bin/env python3
"""Candidate papers for the daily sets: discovery and bookkeeping of data/candidates.json.

Lists the papers on total synthesis published online in the listed journals during the last N days and merges
them into data/candidates.json. Standard library only. Sources (no key):
  - OpenAlex (api.openalex.org): works of each journal found by
      "abstract"  phrases of TERMS in the title or the abstract,
      "fulltext"  the phrase "total synthesis" anywhere in the indexed full text,
      "concept"   the OpenAlex concept "Total synthesis";
  - Europe PMC (www.ebi.ac.uk/europepmc): the same journals, phrase in the abstract or in the deposited full
    text ("epmc"); it also tells which papers have a full text (PMC id) and supplementary files there.
Source needing a key, skipped without one (so the scheduled cloud runs are unaffected):
  - Springer Nature Meta API (api.springernature.com): Nature, Nature Chemistry and Nature Synthesis, route
    "springer". The free plan has no title: and no OR, and refuses a page above 25, so a small journal is
    fetched whole and matched here while Nature is queried one phrase at a time. Key from SPRINGER_API_KEY, or the file named by
    SPRINGER_API_KEY_FILE; it is never stored in the repository and is scrubbed from error text.
Methodology papers (a new reaction, usually with a proposed mechanism and a substrate table) of the same journals
come from Europe PMC: "reaction" = one of METHOD_TERMS in the title or the abstract, "mechanism" = in addition the
phrase "proposed mechanism" (or a close wording) in the deposited full text.
The title is never required to contain "total synthesis". The script does not judge the chemistry: every new
candidate is "unscreened"; the fields written by the runs (screen, access, sequences, note) are kept.

Usage:
  python3 src/discover.py                 print what would change
  python3 src/discover.py --write         update data/candidates.json
  python3 src/discover.py --offline --write   only recompute usedIn from the problems (no network)
  python3 src/discover.py --self-test
Reading and updating the queue without loading the whole file (it holds about a thousand candidates):
  python3 src/discover.py --next 15       what to handle next: open sequences, candidates to screen, to read
  python3 src/discover.py --show DOI ...  the full records of these candidates
  python3 src/discover.py --apply FILE    set the run's fields from FILE, a JSON list of
                                          {"doi", and any of "screen", "access", "note", "sequences"} (each field
                                          given replaces the stored one; "sequences" is the whole list); a doi not
                                          in the queue is added when "title", "journal" and "published" are given
Options: --days N (default 183), --today YYYY-MM-DD (default: date in America/New_York).

data/candidates.json: {"version": 1, "searches": [...], "candidates": [...]}; a candidate:
  doi, title, journal, published (online date), foundBy [routes], firstSeen, lastSeen,
  oa {status, url}, pmcid, fullText (Europe PMC has the full text), suppl (it has supplementary files),
  usedIn [problem ids with this DOI], priority (0 to 13: order of screening as a synthesis paper),
  method (0 to 3: order of screening as a methodology paper)                    -- written by this script
  screen  "unscreened" | "total-synthesis" | "methodology" | "other"
  access  "unread" | "full-text" | "full-text+si" | "abstract-only" | "blocked"
  sequences [{ref, summary, fit, status, problemId?, reason?}], note            -- written by the runs
"""
import argparse
import datetime
import gzip
import html
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "data", "candidates.json")
PROBLEMS = os.path.join(ROOT, "data", "problems.json")
ARCHIVE = os.path.join(ROOT, "data", "archive.json.gz")

# Journals of the advanced level (scheduled-task prompt, step 4): name -> ISSNs.
JOURNALS = {
    "J. Am. Chem. Soc.": ["0002-7863"],
    "Angew. Chem. Int. Ed.": ["1433-7851"],
    "Nature": ["0028-0836"],
    "Science": ["0036-8075"],
    "Nature Chemistry": ["1755-4330"],
    "Nature Synthesis": ["2731-0582"],
    "Chem": ["2451-9294"],
}
TERMS = [
    "total synthesis", "total syntheses", "formal synthesis", "asymmetric synthesis of",
    "enantioselective synthesis of", "concise synthesis", "collective synthesis", "divergent synthesis",
    "biomimetic synthesis", "bioinspired synthesis", "step synthesis", "natural product", "natural products",
    "alkaloid", "alkaloids", "terpenoid", "terpenoids", "diterpenoid", "sesquiterpenoid", "polyketide",
]
METHOD_TERMS = [
    "cascade", "tandem", "domino", "one-pot", "rearrangement", "annulation", "cyclization", "cycloaddition",
    "ring expansion", "ring contraction", "dearomatization", "skeletal editing", "multicomponent",
]
MECHANISM = ["proposed mechanism", "plausible mechanism", "mechanistic proposal", "proposed catalytic cycle"]
CONCEPT = "C35753019"  # OpenAlex concept "Total synthesis"
SKIP_TITLES = ("correction", "erratum", "retraction", "addition and correction", "corrigendum")
RUN_FIELDS = {"screen": "unscreened", "access": "unread", "sequences": [], "note": ""}
UA = "onepot-puzzles-discovery/1 (python-urllib)"

# Springer Nature Meta API. issn: and the online-date range are on the free plan; title: is not.
SPRINGER_API = "https://api.springernature.com/meta/v2/json"
SPRINGER_ISSNS = {"0028-0836": "Nature", "1755-4330": "Nature Chemistry", "2731-0582": "Nature Synthesis"}
SPRINGER_PAGE = 25       # the free plan refuses a larger page (403)
SPRINGER_MAX_PAGES = 24  # 600 records per query
SPRINGER_SCAN_MAX = 500  # fetch a journal's whole window up to this many records, else query phrase by phrase
_SECRETS = []


def scrub(text):
    """Error text with any API key replaced; these strings reach the public feedback log."""
    out = str(text)
    for secret in _SECRETS:
        if secret:
            out = out.replace(secret, "<key>").replace(urllib.parse.quote(secret), "<key>")
    return out


BUDGET = 480  # seconds for all requests of one run; later queries are skipped with a warning
_start = time.time()


def get_json(url, tries=3):
    for k in range(tries):
        if time.time() - _start > BUDGET:
            raise TimeoutError("time budget of %d s used up" % BUDGET)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or k == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if k == tries - 1:
                raise
        time.sleep(3 * (k + 1))


def norm_doi(doi):
    doi = (doi or "").strip().lower()
    for p in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.startswith(p):
            doi = doi[len(p):]
    return doi


def openalex(issn, since, flt):
    """Works of one journal matching one filter; yields dicts."""
    base = ("https://api.openalex.org/works?per-page=200&select=doi,title,publication_date,open_access,type"
            "&filter=primary_location.source.issn:%s,from_publication_date:%s,%s" % (issn, since, flt))
    cursor = "*"
    while cursor:
        d = get_json(base + "&cursor=" + urllib.parse.quote(cursor))
        for w in d.get("results", []):
            yield w
        cursor = d.get("meta", {}).get("next_cursor") if d.get("results") else None


def openalex_filters():
    phrases = " OR ".join('"%s"' % t for t in TERMS)
    q = urllib.parse.quote
    return {
        "abstract": "title_and_abstract.search:" + q("(" + phrases + ")"),
        "fulltext": "fulltext.search:" + q('"total synthesis"'),
        "concept": "concepts.id:" + CONCEPT,
    }


def epmc(query):
    """Europe PMC search; yields result dicts (resultType=lite)."""
    cursor = "*"
    while cursor:
        url = ("https://www.ebi.ac.uk/europepmc/webservices/rest/search?format=json&resultType=lite&pageSize=1000"
               "&query=%s&cursorMark=%s" % (urllib.parse.quote(query), urllib.parse.quote(cursor)))
        d = get_json(url)
        res = d.get("resultList", {}).get("result", [])
        for r in res:
            yield r
        nxt = d.get("nextCursorMark")
        cursor = nxt if res and nxt and nxt != cursor else None


def springer_key():
    """Meta API key from SPRINGER_API_KEY, or from the file named by SPRINGER_API_KEY_FILE; None when unset."""
    key = (os.environ.get("SPRINGER_API_KEY") or "").strip()
    if not key:
        path = (os.environ.get("SPRINGER_API_KEY_FILE") or "").strip()
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                key = f.read().strip()
    if key and key not in _SECRETS:
        _SECRETS.append(key)
    return key or None


def springer_url(q, key, start, page):
    return "%s?q=%s&s=%d&p=%d&api_key=%s" % (
        SPRINGER_API, urllib.parse.quote(q), start, page, urllib.parse.quote(key))


def springer_total(q, key):
    """How many records a query matches, in one request; 0 when the API reports none."""
    try:
        res = (get_json(springer_url(q, key, 1, 1)).get("result") or [{}])[0]
    except urllib.error.HTTPError as e:
        if e.code == 404:  # "No data was found for the given query"
            return 0
        raise
    try:
        return int(res.get("total") or 0)
    except (TypeError, ValueError):
        return 0


def springer(q, key):
    """Records of one Meta API query; yields record dicts.

    The API answers both an empty result and a start past the end with 404 rather than an empty
    page, so that code ends the query; paging also stops on the reported total.
    """
    start, total = 1, None
    for _ in range(SPRINGER_MAX_PAGES):
        try:
            d = get_json(springer_url(q, key, start, SPRINGER_PAGE))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return
            raise
        if total is None:
            res = (d.get("result") or [{}])[0]
            try:
                total = int(res.get("total") or 0)
            except (TypeError, ValueError):
                total = 0
        recs = d.get("records") or []
        for r in recs:
            yield r
        start += SPRINGER_PAGE
        if len(recs) < SPRINGER_PAGE or (total and start > total):
            return


def springer_queries(issn, since, today, key):
    """Queries covering one journal's window.

    A small journal is fetched whole. A large one (Nature carries over two thousand items in half a
    year, most of them not research papers) is narrowed phrase by phrase first, since the free plan has
    no OR. Either way springer_routes decides what counts, so the phrase queries only reduce what is
    fetched: a free-text hit alone proves nothing, because the API matches reference lists too.
    """
    window = "issn:%s onlinedatefrom:%s onlinedateto:%s" % (issn, since, today)
    if springer_total(window, key) <= SPRINGER_SCAN_MAX:
        return [window]
    return ['%s "%s"' % (window, t) for t in TERMS + METHOD_TERMS]


def springer_routes(title, abstract):
    """Routes a Meta API record earns; matched here because title: needs the paid plan."""
    text = ((title or "") + " " + (abstract or "")).lower()
    routes = []
    if any(t in text for t in TERMS):
        routes.append("springer")
    if any(t in text for t in METHOD_TERMS):
        routes.append("reaction")
    return routes


def used_dois():
    """DOI -> problem ids, from data/problems.json and the archive."""
    out = {}
    sets = []
    if os.path.exists(PROBLEMS):
        with open(PROBLEMS) as f:
            sets += json.load(f).get("sets", [])
    if os.path.exists(ARCHIVE):
        with gzip.open(ARCHIVE, "rt") as f:
            sets += json.load(f).get("sets", [])
    for s in sets:
        for p in s.get("problems", []):
            doi = norm_doi(p.get("source", {}).get("doi"))
            if doi:
                out.setdefault(doi, []).append(p["id"])
    return out


def merge(store, found, today):
    """Merge found {doi: record} into store; returns the number of new candidates."""
    by = {c["doi"]: c for c in store["candidates"]}
    new = 0
    for doi, rec in found.items():
        c = by.get(doi)
        if c is None:
            c = {"doi": doi, "firstSeen": today}
            c.update({k: (list(v) if isinstance(v, list) else v) for k, v in RUN_FIELDS.items()})
            store["candidates"].append(c)
            by[doi] = c
            new += 1
        c["foundBy"] = sorted(set(c.get("foundBy", [])) | set(rec.get("foundBy", [])))
        for k in ("title", "journal", "published", "oa", "pmcid", "fullText", "suppl"):
            if rec.get(k) not in (None, ""):
                c[k] = rec[k]
        c["lastSeen"] = today
    return new


def priority(c):
    """Order of screening (higher first): how specifically the routes point to a synthesis paper."""
    by = set(c.get("foundBy", []))
    title = (c.get("title") or "").lower()
    return (3 * ("concept" in by) + 2 * ("epmc" in by) + 2 * ("springer" in by)
            + ("abstract" in by) + ("fulltext" in by)
            + 2 * ("synthes" in title) + 2 * ("total synthes" in title))


def method(c):
    """Order of screening as a methodology paper (higher first)."""
    by = set(c.get("foundBy", []))
    return 2 * ("mechanism" in by) + ("reaction" in by)


def finish(store):
    used = used_dois()
    for c in store["candidates"]:
        c["usedIn"] = sorted(set(used.get(c["doi"], [])))
        for k, v in RUN_FIELDS.items():
            c.setdefault(k, list(v) if isinstance(v, list) else v)
        c.setdefault("fullText", False)
        c.setdefault("suppl", False)
        c["priority"] = priority(c)
        c["method"] = method(c)
    store["candidates"].sort(key=lambda c: (c.get("published", ""), c["doi"]), reverse=True)


def discover(since, today):
    found, errors = {}, []

    def add(doi, route, **kw):
        doi = norm_doi(doi)
        title = html.unescape(kw.get("title") or "").strip()
        if "title" in kw:
            kw["title"] = title
        if not doi or title.lower().startswith(SKIP_TITLES):
            return
        rec = found.setdefault(doi, {"foundBy": []})
        if route and route not in rec["foundBy"]:
            rec["foundBy"].append(route)
        for k, v in kw.items():
            if v not in (None, "") and (k not in rec or k in ("pmcid", "fullText", "suppl")):
                rec[k] = v

    for journal, issns in JOURNALS.items():
        for issn in issns:
            for route, flt in openalex_filters().items():
                try:
                    for w in openalex(issn, since, flt):
                        if w.get("type") not in (None, "article"):
                            continue
                        oa = w.get("open_access") or {}
                        add(w.get("doi"), route, title=w.get("title"), journal=journal,
                            published=w.get("publication_date"),
                            oa={"status": oa.get("oa_status"), "url": oa.get("oa_url")})
                except Exception as e:  # one failed query must not lose the others
                    errors.append("openalex %s %s: %s" % (journal, route, e))
    # Europe PMC: all journals in one query per route (lite records carry the journal ISSN).
    by_issn = {i: j for j, issns in JOURNALS.items() for i in issns}
    allj = "(" + " OR ".join('ISSN:"%s"' % i for i in by_issn) + ")"
    dates = "FIRST_PDATE:[%s TO %s]" % (since, today)

    def journal_of(r):
        for i in by_issn:
            if i in (r.get("journalIssn") or ""):
                return by_issn[i]
        return None

    terms = "(" + " OR ".join('"%s"' % t for t in METHOD_TERMS) + ")"
    reaction = "(TITLE:%s OR ABSTRACT:%s)" % (terms, terms)
    mech = "(" + " OR ".join('BODY:"%s"' % t for t in MECHANISM) + ")"
    routes = (
        ("epmc", '(ABSTRACT:"total synthesis" OR TITLE:"total synthesis" OR BODY:"total synthesis")'),
        ("reaction", reaction),
        ("mechanism", reaction + " AND " + mech),
    )
    for route, cond in routes:
        try:
            for r in epmc("%s AND %s AND %s" % (allj, cond, dates)):
                add(r.get("doi"), route, title=r.get("title"), journal=journal_of(r),
                    published=r.get("firstPublicationDate"))
        except Exception as e:
            errors.append("epmc %s: %s" % (route, e))
    # Which papers of these journals have their full text in Europe PMC (one listing for all candidates).
    try:
        full = {norm_doi(r.get("doi")): r for r in epmc("%s AND IN_EPMC:Y AND %s" % (allj, dates))}
        for d, rec in found.items():
            r = full.get(d)
            rec["fullText"] = bool(r)
            if r:
                rec["pmcid"] = r.get("pmcid") or rec.get("pmcid")
                rec["suppl"] = r.get("hasSuppl") == "Y"
    except Exception as e:
        errors.append("epmc full-text listing (fullText, pmcid, suppl not refreshed): %s" % e)
    # Springer Nature's own index, last: a slow or failing query here cannot starve the routes above,
    # and without a key the whole block is skipped.
    key = springer_key()
    if key:
        for issn, journal in SPRINGER_ISSNS.items():
            try:
                for q in springer_queries(issn, since, today, key):
                    for r in springer(q, key):
                        title = r.get("title") or ""
                        for route in springer_routes(title, r.get("abstract")):
                            add(r.get("doi"), route, title=title, journal=journal,
                                published=(r.get("publicationDate") or "")[:10])
            except Exception as e:
                errors.append("springer %s: %s" % (journal, scrub(e)))
    return found, errors


def summary(store, since):
    cs = [c for c in store["candidates"] if c.get("published", "") >= since]
    readable = [c for c in cs if c.get("fullText")]
    open_seq = sum(1 for c in store["candidates"] for s in c.get("sequences", []) if s.get("status") == "open")
    return {
        "inWindow": len(cs),
        "readable": len(readable),
        "readableUnused": sum(1 for c in readable if not c["usedIn"]),
        "unscreened": sum(1 for c in cs if c.get("screen") == "unscreened"),
        "readableUnscreened": sum(1 for c in readable if c.get("screen") == "unscreened"),
        "readableMethod": sum(1 for c in readable if c.get("method", 0) > 0 and not c["usedIn"]),
        "readableMechanism": sum(1 for c in readable if c.get("method", 0) >= 2 and not c["usedIn"]),
        "openSequences": open_seq,
    }


def line(c):
    return "%s | %s | p%d m%d | %s%s | %s" % (
        c["doi"], c.get("published", ""), c.get("priority", 0), c.get("method", 0),
        (c.get("pmcid") or "no full text") + ("+suppl" if c.get("suppl") else ""),
        " | used %d" % len(c["usedIn"]) if c.get("usedIn") else "", (c.get("title") or "")[:110])


def show_next(store, since, n):
    """Compact view of what a run handles next; never the whole file."""
    cs = [c for c in store["candidates"] if c.get("published", "") >= since]
    print("OPEN SEQUENCES (fit | doi | published | ref | summary)")
    k = 0
    for c in store["candidates"]:
        for q in c.get("sequences", []):
            if q.get("status") == "open":
                k += 1
                print("  %s | %s | %s | %s | %s" % (q.get("fit"), c["doi"], c.get("published", ""), q.get("ref", ""),
                                                 (q.get("summary") or "")[:160]))
    if not k:
        print("  none")
    new = lambda c: c.get("screen") == "unscreened" and c.get("fullText") and not c.get("usedIn")
    recent = lambda c: c.get("published", "")
    groups = (
        ("TO SCREEN, synthesis order (unscreened, full text; highest priority, most recent first)",
         sorted([c for c in cs if new(c) and c.get("priority", 0) > 1],
                key=lambda c: (c.get("priority", 0), recent(c)), reverse=True)),
        ("TO SCREEN, methodology order (unscreened, full text; highest method, most recent first)",
         sorted([c for c in cs if new(c) and c.get("method", 0) > 0],
                key=lambda c: (c.get("method", 0), recent(c)), reverse=True)),
        ("TO READ, screened total-synthesis and not read yet",
         sorted([c for c in cs if c.get("screen") == "total-synthesis" and not c.get("sequences")
                 and not c.get("usedIn")], key=lambda c: (bool(c.get("fullText")), recent(c)), reverse=True)),
        ("TO READ AGAIN, used before the queue existed (no sequences recorded)",
         sorted([c for c in cs if c.get("usedIn") and not c.get("sequences")], key=recent, reverse=True)),
        ("TO READ, screened methodology and not read yet",
         sorted([c for c in cs if c.get("screen") == "methodology" and not c.get("sequences")],
                key=lambda c: (c.get("method", 0), recent(c)), reverse=True)),
    )
    for title, g in groups:
        print("%s: %d, showing %d (doi | published | priority, method | full text | title)" % (title, len(g), min(n, len(g))))
        for c in g[:n]:
            print("  " + line(c))


def apply_updates(store, updates, today):
    """Set the run's fields; returns (changed, problems)."""
    by = {c["doi"]: c for c in store["candidates"]}
    changed, problems = 0, []
    for u in updates:
        doi = norm_doi(u.get("doi"))
        c = by.get(doi)
        if c is None:
            if not (doi and u.get("title") and u.get("journal") and u.get("published")):
                problems.append("%s: not in the queue (give title, journal and published to add it)" % (doi or "?"))
                continue
            c = {"doi": doi, "title": u["title"], "journal": u["journal"], "published": u["published"],
                 "foundBy": ["manual"], "firstSeen": today, "lastSeen": today}
            store["candidates"].append(c)
            by[doi] = c
        bad = [k for k in u if k not in RUN_FIELDS and k not in ("doi", "title", "journal", "published")]
        if bad:
            problems.append("%s: fields not set by the runs: %s" % (doi, ", ".join(bad)))
            continue
        if "screen" in u and u["screen"] not in ("unscreened", "total-synthesis", "methodology", "other"):
            problems.append("%s: unknown screen %r" % (doi, u["screen"]))
            continue
        if "sequences" in u and len(u["sequences"]) < len(c.get("sequences", [])):
            problems.append("%s: sequences are never deleted (%d given, %d stored)"
                            % (doi, len(u["sequences"]), len(c.get("sequences", []))))
            continue
        for k in RUN_FIELDS:
            if k in u:
                c[k] = u[k]
        changed += 1
    return changed, problems


def self_test():
    store = {"version": 1, "searches": [], "candidates": [
        {"doi": "10.1/a", "firstSeen": "2026-01-01", "screen": "total-synthesis", "access": "full-text",
         "sequences": [{"ref": "5 to 7", "status": "open"}], "note": "kept", "foundBy": ["abstract"]}]}
    found = {"10.1/a": {"foundBy": ["epmc"], "title": "T", "pmcid": "PMC1", "fullText": True},
             "10.1/b": {"foundBy": ["concept"], "title": "U", "published": "2026-02-02"}}
    n = merge(store, found, "2026-03-03")
    finish(store)
    a = next(c for c in store["candidates"] if c["doi"] == "10.1/a")
    b = next(c for c in store["candidates"] if c["doi"] == "10.1/b")
    os.environ.pop("SPRINGER_API_KEY", None)
    os.environ.pop("SPRINGER_API_KEY_FILE", None)
    no_key = springer_key() is None
    os.environ["SPRINGER_API_KEY"] = "SEKRIT"
    got_key = springer_key() == "SEKRIT"
    scrubbed = scrub("GET %s?api_key=SEKRIT failed" % SPRINGER_API) == "GET %s?api_key=<key> failed" % SPRINGER_API
    os.environ.pop("SPRINGER_API_KEY", None)
    checks = [
        n == 1,
        no_key and got_key and scrubbed,
        springer_routes("Total synthesis of X", None) == ["springer"],
        springer_routes("A cascade annulation", "") == ["reaction"],
        springer_routes("Enantioselective synthesis of Y by ring expansion", "") == ["springer", "reaction"],
        springer_routes("A quantum dot laser", "nothing of interest here") == [],
        priority({"foundBy": ["springer"], "title": "T"}) == 2,
        SPRINGER_PAGE <= 25 and "&p=25" in springer_url("q", "K", 1, SPRINGER_PAGE),
        springer_url("issn:1", "K", 26, 25).endswith("&s=26&p=25&api_key=K"),
        a["screen"] == "total-synthesis" and a["note"] == "kept" and len(a["sequences"]) == 1,
        a["foundBy"] == ["abstract", "epmc"] and a["fullText"] is True and a["firstSeen"] == "2026-01-01",
        b["screen"] == "unscreened" and b["access"] == "unread" and b["sequences"] == [] and b["fullText"] is False,
        store["candidates"][0]["doi"] == "10.1/b",
        priority({"foundBy": ["concept", "epmc"], "title": "Total Synthesis of X"}) == 9 and b["priority"] == 3,
        method({"foundBy": ["mechanism", "reaction"]}) == 3 and b["method"] == 0,
        norm_doi("https://doi.org/10.1021/JACS.6C06760") == "10.1021/jacs.6c06760",
        summary(store, "2026-01-01")["openSequences"] == 1,
        apply_updates(store, [{"doi": "10.1/B", "screen": "methodology", "note": "n"}], "2026-03-04") == (1, [])
        and b["screen"] == "methodology" and b["note"] == "n",
        apply_updates(store, [{"doi": "10.1/a", "sequences": []}], "2026-03-04")[0] == 0,
        apply_updates(store, [{"doi": "10.1/b", "fullText": True}], "2026-03-04")[0] == 0,
        apply_updates(store, [{"doi": "10.1/c"}], "2026-03-04")[0] == 0,
        apply_updates(store, [{"doi": "10.1/c", "title": "V", "journal": "J", "published": "2026-02-01",
                               "screen": "total-synthesis"}], "2026-03-04")[0] == 1 and len(store["candidates"]) == 3,
    ]
    print("%d/%d as expected" % (sum(checks), len(checks)))
    return 0 if all(checks) else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=183)
    ap.add_argument("--today")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--next", type=int, metavar="N")
    ap.add_argument("--show", nargs="+", metavar="DOI")
    ap.add_argument("--apply", metavar="FILE")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if a.today:
        today = a.today
    else:
        try:
            from zoneinfo import ZoneInfo
            today = datetime.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        except Exception:
            today = datetime.date.today().isoformat()
    since = (datetime.date.fromisoformat(today) - datetime.timedelta(days=a.days)).isoformat()
    store = {"version": 1, "searches": [], "candidates": []}
    if os.path.exists(PATH):
        with open(PATH) as f:
            store = json.load(f)
    if a.next is not None or a.show or a.apply:
        if a.apply:
            with open(a.apply) as f:
                changed, problems = apply_updates(store, json.load(f), today)
            finish(store)
            with open(PATH, "w") as f:
                json.dump(store, f, indent=1, ensure_ascii=False)
                f.write("\n")
            print("applied %d update(s) to data/candidates.json" % changed)
            for m in problems:
                print("NOT APPLIED: " + m)
        for d in a.show or []:
            c = next((c for c in store["candidates"] if c["doi"] == norm_doi(d)), None)
            print(json.dumps(c, indent=1, ensure_ascii=False) if c else "%s: not in the queue" % d)
        if a.next is not None:
            show_next(store, since, a.next)
        return 0
    new, errors = 0, []
    if not a.offline:
        found, errors = discover(since, today)
        new = merge(store, found, today)
    finish(store)
    s = summary(store, since)
    if not a.offline:
        entry = dict(date=today, since=since, new=new, errors=len(errors), **s)
        store["searches"] = [x for x in store.get("searches", []) if x.get("date") != today][-59:] + [entry]
    print("window %s to %s: %d candidates (%d new), %d with full text in Europe PMC (%d not used yet), "
          "%d unscreened (%d of them readable), %d readable unused methodology candidates (%d with a mechanism "
          "phrase), %d open sequences"
          % (since, today, s["inWindow"], new, s["readable"], s["readableUnused"], s["unscreened"],
             s["readableUnscreened"], s["readableMethod"], s["readableMechanism"], s["openSequences"]))
    for e in errors:
        print("WARNING: " + e)
    if a.write:
        with open(PATH, "w") as f:
            json.dump(store, f, indent=1, ensure_ascii=False)
            f.write("\n")
        print("wrote data/candidates.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
