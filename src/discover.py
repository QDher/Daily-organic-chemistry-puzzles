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
The title is never required to contain "total synthesis". The script does not judge the chemistry: every new
candidate is "unscreened"; the fields written by the runs (screen, access, sequences, note) are kept.

Usage:
  python3 src/discover.py                 print what would change
  python3 src/discover.py --write         update data/candidates.json
  python3 src/discover.py --offline --write   only recompute usedIn from the problems (no network)
  python3 src/discover.py --self-test
Options: --days N (default 183), --today YYYY-MM-DD (default: date in America/New_York).

data/candidates.json: {"version": 1, "searches": [...], "candidates": [...]}; a candidate:
  doi, title, journal, published (online date), foundBy [routes], firstSeen, lastSeen,
  oa {status, url}, pmcid, fullText (Europe PMC has the full text), suppl (it has supplementary files),
  usedIn [problem ids with this DOI], priority (0 to 11: order of screening)    -- written by this script
  screen  "unscreened" | "total-synthesis" | "other"
  access  "unread" | "full-text" | "full-text+si" | "abstract-only" | "blocked"
  sequences [{ref, summary, fit, status, problemId?, reason?}], note            -- written by the runs
"""
import argparse
import datetime
import gzip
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
CONCEPT = "C35753019"  # OpenAlex concept "Total synthesis"
SKIP_TITLES = ("correction", "erratum", "retraction", "addition and correction", "corrigendum")
RUN_FIELDS = {"screen": "unscreened", "access": "unread", "sequences": [], "note": ""}
UA = "onepot-puzzles-discovery/1 (python-urllib)"


def get_json(url, tries=4):
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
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
    """Europe PMC search; yields result dicts (resultType=core)."""
    cursor = "*"
    while cursor:
        url = ("https://www.ebi.ac.uk/europepmc/webservices/rest/search?format=json&resultType=core&pageSize=200"
               "&query=%s&cursorMark=%s" % (urllib.parse.quote(query), urllib.parse.quote(cursor)))
        d = get_json(url)
        res = d.get("resultList", {}).get("result", [])
        for r in res:
            yield r
        nxt = d.get("nextCursorMark")
        cursor = nxt if res and nxt and nxt != cursor else None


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
    return (3 * ("concept" in by) + 2 * ("epmc" in by) + ("abstract" in by) + ("fulltext" in by)
            + 2 * ("synthes" in title) + 2 * ("total synthes" in title))


def finish(store):
    used = used_dois()
    for c in store["candidates"]:
        c["usedIn"] = sorted(set(used.get(c["doi"], [])))
        for k, v in RUN_FIELDS.items():
            c.setdefault(k, list(v) if isinstance(v, list) else v)
        c.setdefault("fullText", False)
        c.setdefault("suppl", False)
        c["priority"] = priority(c)
    store["candidates"].sort(key=lambda c: (c.get("published", ""), c["doi"]), reverse=True)


def discover(since, today):
    found, errors = {}, []

    def add(doi, route, **kw):
        doi = norm_doi(doi)
        title = (kw.get("title") or "").strip()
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
            q = ('ISSN:"%s" AND (ABSTRACT:"total synthesis" OR TITLE:"total synthesis" OR BODY:"total synthesis")'
                 ' AND FIRST_PDATE:[%s TO %s]' % (issn, since, today))
            try:
                for r in epmc(q):
                    add(r.get("doi"), "epmc", title=r.get("title"), journal=journal,
                        published=r.get("firstPublicationDate"), pmcid=r.get("pmcid"),
                        fullText=bool(r.get("pmcid")) and r.get("inEPMC") == "Y", suppl=r.get("hasSuppl") == "Y")
            except Exception as e:
                errors.append("epmc %s: %s" % (journal, e))
    # Full-text availability of the candidates Europe PMC did not return by phrase.
    todo = [d for d, r in found.items() if "fullText" not in r]
    for i in range(0, len(todo), 40):
        q = " OR ".join('DOI:"%s"' % d for d in todo[i:i + 40])
        try:
            for r in epmc(q):
                d = norm_doi(r.get("doi"))
                if d in found:
                    found[d].update(pmcid=r.get("pmcid") or found[d].get("pmcid"),
                                    fullText=bool(r.get("pmcid")) and r.get("inEPMC") == "Y",
                                    suppl=r.get("hasSuppl") == "Y")
        except Exception as e:
            errors.append("epmc doi lookup: %s" % e)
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
        "openSequences": open_seq,
    }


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
    checks = [
        n == 1,
        a["screen"] == "total-synthesis" and a["note"] == "kept" and len(a["sequences"]) == 1,
        a["foundBy"] == ["abstract", "epmc"] and a["fullText"] is True and a["firstSeen"] == "2026-01-01",
        b["screen"] == "unscreened" and b["access"] == "unread" and b["sequences"] == [] and b["fullText"] is False,
        store["candidates"][0]["doi"] == "10.1/b",
        priority({"foundBy": ["concept", "epmc"], "title": "Total Synthesis of X"}) == 9 and b["priority"] == 3,
        norm_doi("https://doi.org/10.1021/JACS.6C06760") == "10.1021/jacs.6c06760",
        summary(store, "2026-01-01")["openSequences"] == 1,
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
          "%d unscreened (%d of them readable), %d open sequences"
          % (since, today, s["inWindow"], new, s["readable"], s["readableUnused"], s["unscreened"],
             s["readableUnscreened"], s["openSequences"]))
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
