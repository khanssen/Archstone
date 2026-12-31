#!/usr/bin/env python3
"""Build the FedRAMP 20x adoption page from a FedRAMP Marketplace export.

Reads one marketplace snapshot (the JSON the marketplace "Export JSON" button
produces, optionally gzipped) and writes a self-contained static page: all
numbers computed here, charts drawn as inline SVG, data embedded, nothing
fetched by the visitor's browser.

Usage:
  python3 scripts/fedramp/build_page.py \
      --snapshot data/fedramp/raw/products-2026-10-16.json.gz \
      --grc data/fedramp/grc-vendors.json \
      --out fedramp-20x-adoption \
      --history data/fedramp/history.csv

Fails loudly (non-zero exit) if the export no longer looks like the schema
this was written against, so a marketplace redesign breaks the build instead
of silently publishing wrong numbers.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import html
import io
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PMO = "Federal Risk and Authorization Management Program"
# From the Nov 3, 2026 export the PMO's own entry on 20x listings is named for its parent agency.
# GSA is also a real sponsor of traditional authorizations, so the alias applies to 20x listings only.
GSA = "General Services Administration"
GSA_ID, PMO_ID = "22-019", "22-092"      # FedRAMP agency IDs (fedramp-agencies.json; the PMO has none listed)
GENUINE_GSA: set[str] = set()            # listings with a GSA ATO recorded under GSA's own agency ID


def load_genuine_gsa(ledger_path: Path | None) -> None:
    """Listings where FedRAMP's ATO table or old feed records an ATO under GSA's own agency ID (22-019),
    as opposed to the PMO (22-092), which the Nov 3, 2026 export showed under GSA's name."""
    GENUINE_GSA.clear()
    if not ledger_path or not ledger_path.exists():
        return
    for e in json.loads(ledger_path.read_text(encoding="utf-8")).get("atos", []):
        if e.get("agency_key") == GSA_ID and set(e.get("sources", {})) & {"table", "legacy"}:
            GENUINE_GSA.add(e["product_id"])


def agency_skip(p: dict) -> set[str]:
    """Agency names that are not agency ATOs on this listing. The PMO never is. GSA is dropped on 20x and
    Program-path listings, where the export's name-only data can't tell GSA from the PMO, unless an
    agency ID shows a GSA ATO of its own; on traditional Agency-path listings GSA counts as an agency."""
    skip = {PMO}
    if (p.get("cert_type") != "Rev5" or p.get("cert_path") == "Program") and p.get("id") not in GENUINE_GSA:
        skip.add(GSA)
    return skip
GRC_TAG = "Governance, Risk, and Compliance (GRC)"
REQUIRED_FIELDS = {"id", "csp", "cso", "status", "cert_type", "cert_date",
                   "cert_path", "cert_class",
                   "agency_authorizations", "independent_assessor"}
MIN_RECORDS = 300
SITE = "https://www.archstonesecurity.com"
PAGE_PATH = "/fedramp-20x-adoption/"
MARKETPLACE_URL = "https://www.fedramp.gov/marketplace/products/"


# --------------------------------------------------------------------------
# Loading and validation
# --------------------------------------------------------------------------

def load_snapshot(path: Path) -> tuple[list[dict], str]:
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    digest = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw)
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), None)
    if not isinstance(data, list) or len(data) < MIN_RECORDS:
        sys.exit(f"build_page: expected a list of >= {MIN_RECORDS} products, got "
                 f"{type(data).__name__} of length {len(data) if hasattr(data, '__len__') else '?'}")
    missing = REQUIRED_FIELDS - set(data[0].keys())
    if missing:
        sys.exit(f"build_page: export schema changed, missing fields: {sorted(missing)}")
    # The export set impact_level to "Unknown" on every listing from Nov 3, 2026 and dropped the field on
    # Dec 30. Absent means the same as Unknown; apply_legacy() and carry_impact() fill it from earlier data.
    for p in data:
        p.setdefault("impact_level", "Unknown")
    types = Counter(p.get("cert_type") for p in data)
    if "Rev5" not in types or not any(str(t).startswith("20x") for t in types):
        sys.exit(f"build_page: cert_type values unexpected: {dict(types)}")
    # The PMO-presence check that stood here (Nov 3 - Nov 11, 2026) is retired: FedRAMP deleted the PMO's
    # records on Nov 6, so it could never pass again, and agency_skip() now drops the PMO and, on 20x and
    # Program-path listings, GSA by name, so neither can be counted as an agency ATO.
    return data, digest


def unknown_impact(p: dict) -> bool:
    return str(p.get("impact_level") or "").strip() in ("", "Unknown")


def require_impact(products: list[dict]) -> None:
    """Run after carry_impact: refuse to build when most listings still have no impact level."""
    unknown = sum(1 for p in products if unknown_impact(p))
    if unknown > 0.5 * len(products):
        sys.exit(f"build_page: impact level is missing or Unknown on {unknown} of {len(products)} listings "
                 f"and no earlier snapshot fills them. Not building.")


def snapshot_date(path: Path) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", path.name)
    if not m:
        sys.exit(f"build_page: snapshot filename must contain a YYYY-MM-DD date: {path.name}")
    return m.group(1)


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------

def status_target(desc: str) -> str:
    if " to " in desc and desc.startswith("Status changed from"):
        return desc.rsplit(" to ", 1)[1].strip()
    return desc.replace("Status set to", "").strip()


WINDOW = 90   # days, for the time-to-authorization figure


def timeline(p: dict, rev5: bool) -> dict:
    """Start of process, first authorization and later re-certifications from the status log.

    A 20x listing's clock starts at its first event on the 20x track. An "Initial Implementation" event
    counts whatever track it is labeled with: that status exists only on 20x, and FedRAMP has labeled
    some of them traditional (ElevenLabs). Earlier traditional history is left out (Ramp for Government
    was Legacy FedRAMP Ready from June 2025 and entered 20x on Nov 13, 2026).

    first_track is the track of the first certification. A listing first authorized in the pilot is a
    pilot listing for timing even if it has since moved to the 2026 program (Perplexity)."""
    ev = sorted((e for e in (p.get("event_log") or []) if e.get("date") and e.get("description")),
                key=lambda e: e["date"])
    cert_ev = [e for e in ev if status_target(e["description"]).startswith("FedRAMP Certified")]
    certs = [e["date"][:10] for e in cert_ev]
    if rev5:
        starts = [e["date"][:10] for e in ev if status_target(e["description"]) == "Agency Authorization In Process"]
    else:
        starts = [e["date"][:10] for e in ev if not status_target(e["description"]).startswith("FedRAMP Certified")
                  and (str(e.get("cert_type") or "").startswith("20x")
                       or status_target(e["description"]) == "Initial Implementation")]
    first_cert = certs[0] if certs else ""
    start = next((d for d in starts if not first_cert or d <= first_cert), "")
    return {"start": start, "first_cert": first_cert,
            "recert": [d for d in certs[1:] if d != first_cert],
            "first_track": (cert_ev[0].get("cert_type") or "") if cert_ev else "",
            "first_class": (cert_ev[0].get("cert_class") or "") if cert_ev else "",
            "later_grants": [(e["date"][:10], e.get("cert_class") or "") for e in cert_ev[1:]
                             if (e.get("cert_class") or "") != (cert_ev[0].get("cert_class") or "")],
            # entered 20x from traditional status (e.g. Legacy FedRAMP Ready); its clock starts on the 20x track
            # Initial Implementation exists only on 20x even when labeled Rev5 (ElevenLabs), so it doesn't count
            "converted": bool(cert_ev) and any(str(e.get("cert_type") or "") == "Rev5"
                                               and status_target(e["description"]) != "Initial Implementation"
                                               for e in ev if e["date"] < cert_ev[0]["date"])}


def normalise(p: dict, grc: set[str], ai: set[str] | None = None) -> dict:
    skip = agency_skip(p)
    agencies = [a for a in (p.get("agency_authorizations") or []) if a and a not in skip]
    a_kind, a_name = classify_assessor(p.get("independent_assessor") or "")
    assessor = assessor_label(a_name) if a_kind == "3pao" else a_name
    return {
        "id": p["id"],
        "csp": (p.get("csp") or "").strip(),
        "product": (p.get("cso") or "").strip(),
        "track": "Rev5" if p.get("cert_type") == "Rev5" else "20x",
        "cert_type": p.get("cert_type") or "",
        "status": p.get("status") or "",
        "certified": str(p.get("status") or "").startswith("FedRAMP Certified"),
        "path": p.get("cert_path") or "",
        "cls": p.get("cert_class") or "",
        "impact": p.get("impact_level") or "",
        "date": (p.get("cert_date") or "")[:10],
        "tl": (tl := timeline(p, p.get("cert_type") == "Rev5")),
        # Pilot for timing: first authorized in the pilot, whatever program it is in now.
        "pilot": p.get("cert_type") == "20x Pilot" or tl["first_track"] == "20x Pilot",
        # Program the current certification came from. FedRAMP relabeled Persona "20x Pilot" -> "20x" on
        # Dec 17, 2026 with no new certification: its certified date is still the pilot certification's.
        # A listing re-certified under the 2026 program gets a new date (Perplexity) and counts as 20x.
        "cert_program": ("20x Pilot" if p.get("cert_type") == "20x Pilot" or any(
            e.get("cert_type") == "20x Pilot" and str(e.get("description") or "").endswith("to FedRAMP Certified")
            and "from FedRAMP Certified" not in str(e.get("description") or "")
            and (e.get("date") or "")[:10] == (p.get("cert_date") or "")[:10] and p.get("cert_date")
            for e in (p.get("event_log") or [])) else (p.get("cert_type") or "")),
        "kept_agencies": list(p.get("_kept_agencies") or []),
        "first_event": min([(e.get("date") or "")[:10] for e in (p.get("event_log") or []) if e.get("date")]
                           or [(p.get("status_date") or "")[:10]]),
        "agencies": agencies,
        "n_agencies": len(agencies),
        "legacy": list(p.get("_legacy") or []),
        "assessor": assessor,
        "assessor_kind": a_kind,
        "assessor_kept": p.get("_assessor_kept") or "",
        "assessor_id": a_name,
        "grc": provider_key(p.get("csp") or "") in grc,
        "grc_tag": GRC_TAG in (p.get("business_categories") or []),
        "ai_tag": "Artificial Intelligence (AI)" in (p.get("business_categories") or []),
        "has_categories": bool(p.get("business_categories")),
        # AI classification list applies to the 20x track only: some listed providers
        # (Google) also hold non-AI Rev5 authorizations.
        "ai": p.get("cert_type") != "Rev5" and provider_key(p.get("csp") or "") in (ai or set()),
    }


_SUFFIX = re.compile(r"[\s,]+(?:inc|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|plc|gmbh|lp|llp)\.?$", re.I)


def card(r: dict) -> str:
    """Product name linked to its usability card on the marketplace lookup page."""
    return f'<a class="card-lk" href="/fedramp-lookup/?id={esc(r["id"])}">{esc(r["product"])}</a>'


def provider_key(name: str) -> str:
    """Provider name for matching against the classification feeds: case-, space- and
    corporate-suffix-insensitive, so 'Vanta' and 'Vanta Inc.' are the same provider."""
    k = " ".join((name or "").split()).lower()
    while True:
        k2 = _SUFFIX.sub("", k).strip(" ,.")
        if k2 == k:
            return k
        k = k2


# FedRAMP-recognized assessors (3PAOs), loaded from data/fedramp/assessors.json by main().
ASSESSORS: dict = {"index": {}, "prefix": [], "names": {}, "count": 0, "updated": "", "checked": ""}


def _akey(s: str) -> str:
    k = re.sub(r"[^a-z0-9]+", " ", (s or "").lower().replace("&", " and ")).strip()
    return provider_key(k)


def load_assessors(path: Path | None) -> None:
    if not path or not path.exists():
        return
    doc = json.loads(path.read_text(encoding="utf-8"))
    idx, names = {}, {}
    for a in doc["assessors"]:
        names[a["name"]] = a
        for n in [a["name"], a.get("display", "")] + a.get("aliases", []):
            if n:
                idx[_akey(n)] = a["name"]
    ASSESSORS.update(index=idx, names=names, count=len(doc["assessors"]), updated=doc.get("updated", ""),
                     # "checked": last day check_assessors.py found the list identical to FedRAMP's directory.
                     checked=max(doc.get("checked", ""), doc.get("updated", "")),
                     prefix=sorted(idx, key=len, reverse=True))


def classify_assessor(raw: str) -> tuple[str, str]:
    """('3pao', directory name) | ('other', text as listed) | ('pmo', '') | ('none', '')."""
    t = " ".join((raw or "").split())
    low = t.lower()
    if not t or low in {"na", "n/a", "none", "tbd", "-", "—"} or "self-attest" in low or low.startswith("no assessor") \
            or low.startswith("no fedramp"):
        return "none", ""
    if PMO.lower() in low or low in {"fedramp pmo", "fedramp"}:
        return "pmo", ""
    k = _akey(t)
    if k in ASSESSORS["index"]:
        return "3pao", ASSESSORS["index"][k]
    for a in ASSESSORS["prefix"]:      # free-text notes that begin with the assessor's name
        if k.startswith(a + " "):
            return "3pao", ASSESSORS["index"][a]
    return ("other", t) if len(t) <= 80 else ("none", "")


def assessor_label(name: str) -> str:
    a = ASSESSORS["names"].get(name)
    return (a.get("display") or a["name"]) if a else name


def name_key(s: str) -> str:
    s = s.lower().replace("for government", "").replace("government", "")
    return re.sub(r"[^a-z0-9]", "", s)


def months_between(start: str, end: str) -> list[str]:
    y, m = int(start[:4]), int(start[5:7])
    ey, em = int(end[:4]), int(end[5:7])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def shift_months(d: str, months: int) -> str:
    y, m = int(d[:4]), int(d[5:7]) - months
    while m <= 0:
        y, m = y - 1, m + 12
    day = min(int(d[8:10]), 28)
    return f"{y}-{m:02d}-{day:02d}"


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

def stats(ps: list[dict]) -> dict:
    n = len(ps)
    w = sum(1 for p in ps if p["n_agencies"] > 0)
    t = sum(p["n_agencies"] for p in ps)
    return {"n": n, "with": w, "atos": t,
            "share": (w / n) if n else None, "mean": (t / n) if n else None}


def assessor_table(tw_cert: list[dict], pipeline: list[dict]) -> dict:
    """Who assessed 20x: per recognized 3PAO, certified and in-process 20x listings naming them. In-process
    includes Initial Implementation listings the marketplace labels traditional (see "ambiguous")."""
    by: dict[str, dict] = {}
    other: dict[str, list] = defaultdict(list)
    for r, bucket in [(r, "auth") for r in tw_cert] + [(r, "proc") for r in pipeline]:
        if r["assessor_kind"] == "3pao":
            by.setdefault(r["assessor_id"], {"auth": [], "proc": []})[bucket].append(r)
        elif r["assessor_kind"] == "other":
            other[r["assessor"]].append(r)
    rows = []
    for name, d in by.items():
        auth = sorted(d["auth"], key=lambda r: r["date"] or "9999")
        rows.append({"name": name, "label": assessor_label(name), "auth": auth, "proc": d["proc"],
                     "with": sum(1 for r in auth if r["n_agencies"]),
                     "grc": sum(1 for r in auth if r["grc"])})
    # Most 20x listings first, certified and in process together; ties go to the most certified, then alphabetical.
    rows.sort(key=lambda d: (-(len(d["auth"]) + len(d["proc"])), -len(d["auth"]), d["label"].lower()))
    unassessed = [r for r in tw_cert if r["assessor_kind"] in ("none", "pmo")]
    # Recognized assessors that hold a 20x authorization of their own.
    keys = {}
    for name, a in ASSESSORS["names"].items():
        for n in [name, a.get("display", "")] + a.get("aliases", []):
            if n:
                keys[provider_key(n)] = name
    own = [{"assessor": assessor_label(keys[provider_key(r["csp"])]), "r": r}
           for r in tw_cert if provider_key(r["csp"]) in keys]
    return {"rows": rows, "other": dict(other), "unassessed": unassessed, "own": own}


def analyse(rows: list[dict], snap: str) -> dict:
    cert = [r for r in rows if r["certified"]]
    tw_cert = [r for r in cert if r["track"] == "20x"]
    tw_dated = sorted([r for r in tw_cert if r["date"]], key=lambda r: r["date"])
    if not tw_dated:
        sys.exit("build_page: no dated 20x authorizations found")
    first = tw_dated[0]["date"]
    since = [r for r in cert if r["date"] and r["date"] >= first]
    aged_cut = shift_months(snap, 9)

    def pair(f):
        return {t: stats([r for r in since if r["track"] == t and f(r)]) for t in ("Rev5", "20x")}

    comparisons = [
        {"label": f"All authorized since {fmt_date(first)}", "rows": pair(lambda r: True)},
        {"label": f"Authorized at least nine months ago (by {fmt_date(aged_cut)})",
         "rows": pair(lambda r: r["date"] <= aged_cut)},
        {"label": "Moderate impact only", "rows": pair(lambda r: r["impact"] == "Moderate")},
    ]

    months = months_between(first, snap)
    monthly = []
    for mo in months:
        ps = [r for r in tw_dated if r["date"][:7] == mo]
        monthly.append({
            "month": mo,
            "grc": sum(1 for r in ps if r["grc"] and r["n_agencies"] == 0),
            "other": sum(1 for r in ps if not r["grc"] and r["n_agencies"] == 0),
            "agency": sum(1 for r in ps if r["n_agencies"] > 0),
            "products": [r["product"] for r in ps],
        })

    grc_cert = [r for r in tw_cert if r["grc"]]
    grc_providers = sorted({r["csp"] for r in grc_cert}, key=str.lower)

    ambiguous = [r for r in rows if r["track"] == "Rev5" and r["status"] == "Initial Implementation"
                 and not r["agencies"]]
    pipeline = [r for r in rows if r["track"] == "20x" and not r["certified"]
                and r["status"] not in ("Legacy FedRAMP Ready", "Unknown")]

    # Products listed on both tracks: same provider and product name, or the
    # 20x record id is the Rev5 id with a suffix (the marketplace uses "XL").
    rev5 = [r for r in rows if r["track"] == "Rev5"]
    by_id = {r["id"]: r for r in rev5}
    dual = []
    for t in [r for r in rows if r["track"] == "20x"]:
        matches = [r for r in rev5 if r["csp"].lower() == t["csp"].lower()
                   and (name_key(r["product"]) == name_key(t["product"])
                        or name_key(r["product"]) in name_key(t["product"])
                        or name_key(t["product"]) in name_key(r["product"]))]
        base = re.sub(r"[A-Z]+$", "", t["id"])
        if base != t["id"] and base in by_id and by_id[base] not in matches:
            matches.append(by_id[base])
        for r in matches:
            # Both must be authorizations: a "Ready" listing can't carry an agency ATO.
            if r["certified"] and t["certified"]:
                dual.append({"rev5": r, "x20": t})
    dual.sort(key=lambda d: (-d["rev5"]["n_agencies"], d["x20"]["product"].lower()))

    # Every listing in 20x intake or review, plus the traditional-labeled intake listings
    # with no sponsor (see "ambiguous"), for the pipeline table and CSV.
    queue = pipeline + ambiguous
    seen = Counter((r["csp"].lower(), name_key(r["product"])) for r in queue)
    rev5_cert = [r for r in rows if r["track"] == "Rev5" and r["certified"]]
    pipeline_rows = []
    for r in queue:
        notes = []
        if r["track"] == "Rev5":
            notes.append("Labeled traditional, no sponsor")
        if seen[(r["csp"].lower(), name_key(r["product"]))] > 1:
            notes.append("Listed more than once")
        k = name_key(r["product"])
        if any(t["csp"].lower() == r["csp"].lower() and (name_key(t["product"]) == k or k in name_key(t["product"])
               or name_key(t["product"]) in k) for t in rev5_cert):
            notes.append("Similar product authorized on traditional track")
        pipeline_rows.append({**r, "notes": notes, "entered": r["tl"]["start"] or r["first_event"]})
    pipeline_rows.sort(key=lambda r: (r["entered"] or "0000", r["product"].lower()), reverse=True)

    by_class = []
    order = ["Class A", "Class B", "Class C", "Class D"]
    present = sorted({r["cls"] for r in tw_cert}, key=lambda c: order.index(c) if c in order else 99)
    for c in present:
        ps = [r for r in tw_cert if r["cls"] == c]
        impacts = Counter(r["impact"] for r in ps)
        by_class.append({"cls": c if c in order else "Class not listed",
                         "impacts": impacts, **stats(ps)})

    rev5_by_agency = Counter(a for r in cert if r["track"] == "Rev5" for a in set(r["agencies"]))
    # Traditional ATOs that come from the frozen Nov 2 record rather than the current export.
    rev5_legacy = Counter(a for r in cert if r["track"] == "Rev5" and "agency_authorizations" in r["legacy"]
                          for a in set(r["agencies"]))
    x20_by_agency = defaultdict(list)
    for r in tw_cert:
        for ag in set(r["agencies"]):
            x20_by_agency[ag].append(r)
    all_agencies = set(rev5_by_agency) | set(x20_by_agency)
    agency_adopters = sorted(
        ({"agency": ag, "x20": sorted(ps, key=lambda r: r["date"]), "rev5": rev5_by_agency.get(ag, 0),
          "rev5_legacy": rev5_legacy.get(ag, 0)}
         for ag, ps in x20_by_agency.items()),
        key=lambda d: (-len(d["x20"]), -d["rev5"], d["agency"]))
    top_rev5 = [{"agency": ag, "rev5": n, "rev5_legacy": rev5_legacy.get(ag, 0), "x20": len(x20_by_agency.get(ag, []))}
                for ag, n in rev5_by_agency.most_common(10)]

    def share(ps, key):
        n = len(ps)
        k = sum(1 for r in ps if r[key])
        return {"n": n, "k": k, "share": (k / n) if n else None}

    rev5_cert = [r for r in cert if r["track"] == "Rev5"]

    def days(a_, b_):
        return (date.fromisoformat(b_) - date.fromisoformat(a_)).days

    def median(xs):
        xs = sorted(xs)
        if not xs:
            return None
        m = len(xs) // 2
        return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2

    tl_rows = []
    for r in tw_cert:
        t = r["tl"]
        if t["start"] and t["first_cert"]:
            recert = list(t["recert"])
            if r["date"] and r["date"] > t["first_cert"] and r["date"] not in recert:
                recert.append(r["date"])
            tl_rows.append({"r": r, "start": t["start"], "auth": t["first_cert"], "recert": sorted(recert),
                            "to_auth": days(t["start"], t["first_cert"]),
                            "since": days(t["first_cert"], snap)})
    tl_rows.sort(key=lambda d: (d["r"]["pilot"], d["start"], d["auth"]))
    rev5_durs = [days(r["tl"]["start"], r["tl"]["first_cert"]) for r in since
                 if r["track"] == "Rev5" and r["tl"]["start"] and r["tl"]["first_cert"]
                 and r["tl"]["first_cert"] >= first]
    def quart(xs):
        xs = sorted(xs)
        if len(xs) < 4:
            return None, None
        import statistics
        q = statistics.quantiles(xs, n=4)
        return q[0], q[2]

    for d in tl_rows:
        d["elapsed"] = days(d["start"], snap)
    r5_q1, r5_q3 = quart(rev5_durs)
    r5_med = median(rev5_durs)
    pil_wait = [d for d in tl_rows if d["r"]["pilot"] and d["r"]["n_agencies"] == 0]
    timing = {
        "rev5_q1": r5_q1, "rev5_q3": r5_q3,
        "pilot_elapsed_median": median([d["elapsed"] for d in pil_wait]),
        "pilot_wait_n": len(pil_wait),
        "pilot_past_rev5": sum(1 for d in pil_wait if r5_med is not None and d["elapsed"] > r5_med),
        "x20_median": median([d["to_auth"] for d in tl_rows if not d["r"]["pilot"]]),
        "x20_n": sum(1 for d in tl_rows if not d["r"]["pilot"]),
        "pilot_median": median([d["to_auth"] for d in tl_rows if d["r"]["pilot"]]),
        "pilot_n": sum(1 for d in tl_rows if d["r"]["pilot"]),
        "rev5_median": median(rev5_durs), "rev5_n": len(rev5_durs),
        "waiting_median": median([d["since"] for d in tl_rows
                                  if d["r"]["n_agencies"] == 0 and not d["r"]["pilot"]]),
        "waiting_n": sum(1 for d in tl_rows if d["r"]["n_agencies"] == 0 and not d["r"]["pilot"]),
    }
    # Time to a 2026-program authorization, counted so products still in the queue count. A median of the
    # finished ones alone runs low: the program opened in July 2026, so nothing in it can have taken long yet.
    # The figure is the share authorized within WINDOW days among listings that have been in the process at
    # least WINDOW days, which every listing can be measured against.
    open_all = [r for r in rows if r["track"] == "20x" and not r["pilot"] and r["tl"]["start"]]
    old_enough = [r for r in open_all if days(r["tl"]["start"], snap) >= WINDOW]
    within = [r for r in old_enough if r["tl"]["first_cert"] and days(r["tl"]["start"], r["tl"]["first_cert"]) <= WINDOW]
    auth_durs = [days(r["tl"]["start"], r["tl"]["first_cert"]) for r in open_all if r["tl"]["first_cert"]]
    timing["cohort"] = {
        "window": WINDOW, "n": len(old_enough), "k": len(within),
        "waiting": sum(1 for r in old_enough if not r["certified"]),
        "longest": max(auth_durs) if auth_durs else None,
        "open_n": len(open_all), "open_authorized": len(auth_durs),
        # Finished-only median, kept for the record; the pages show it only once half the listings have finished.
        "median_known": len(auth_durs) * 2 >= len(open_all),
    }
    timing["pilot_since_median"] = median([d["since"] for d in pil_wait])
    recent_first = [r for r in tw_cert if r["tl"]["first_cert"] and days(r["tl"]["first_cert"], snap) <= 30]

    grc_share = [
        {"label": "20x certified", "sub": "self-declared GRC tag", "kind": "tag", **share(tw_cert, "grc_tag")},
        {"label": "20x certified", "sub": "GRC classification feed", "kind": "list", **share(tw_cert, "grc")},
        {"label": "20x in process", "sub": "self-declared GRC tag", "kind": "tag", **share(pipeline, "grc_tag")},
        {"label": f"Traditional, authorized since {fmt_date(first)}", "sub": "self-declared GRC tag", "kind": "tag",
         **share([r for r in since if r["track"] == "Rev5"], "grc_tag")},
        {"label": "Traditional, all authorized", "sub": "self-declared GRC tag", "kind": "tag", **share(rev5_cert, "grc_tag")},
    ]
    grc_products = sorted([r for r in tw_cert if r["grc"] or r["grc_tag"]],
                          key=lambda r: (not (r["grc"] and r["grc_tag"]), r["date"] or "9999"))

    adopters = [r for r in tw_cert if r["n_agencies"] > 0]
    adopter_agencies = Counter(a for r in adopters for a in r["agencies"])

    return {
        "snapshot": snap,
        "first": first,
        "days": (date.fromisoformat(snap) - date.fromisoformat(first)).days,
        "records": len(rows),
        "tw_cert": tw_cert,
        "tw_dated": tw_dated,
        "tw_undated": [r for r in tw_cert if not r["date"]],
        "tw_stats": stats(tw_cert),
        "by_class": by_class,
        "grc_share": grc_share,
        "tl_rows": tl_rows,
        "timing": timing,
        "grc_by_track": {
            t: sorted([r for r in cert if r["track"] == t and r["grc"]],
                      key=lambda r: (-r["n_agencies"], r["date"] or "9999", r["product"].lower()))
            for t in ("Rev5", "20x")},
        "grc_products": grc_products,
        "n_agencies_total": len(all_agencies),
        "agency_adopters": agency_adopters,
        "top_rev5": top_rev5,
        "gsa_rev5": rev5_by_agency.get("General Services Administration"),
        "gsa_x20": len(x20_by_agency.get("General Services Administration", [])),
        "grc_cert": grc_cert,
        "grc_stats": stats(grc_cert),
        "grc_providers": grc_providers,
        "comparisons": comparisons,
        "monthly": monthly,
        "pipeline": stats(pipeline),
        "pipeline_recent": sum(1 for r in pipeline if r["tl"]["start"] and days(r["tl"]["start"], snap) <= 30),
        "pipeline_ai": sum(1 for r in pipeline if r["ai_tag"]),
        "recent_first": recent_first,
        "pipeline_tagged": sum(1 for r in pipeline if r["has_categories"]),
        "new_since": {t: sum(1 for r in since if r["track"] == t) for t in ("Rev5", "20x")},
        "x20_moderate": [r for r in tw_cert if r["impact"] == "Moderate"],
        "x20_class_c": [r for r in tw_cert if r["cls"] == "Class C"],
        "x20_classed": sum(1 for r in tw_cert if r["cls"] not in ("", "Unknown")),
        "market": {"products": len(cert), "atos": sum(r["n_agencies"] for r in cert),
                   "top": max(cert, key=lambda r: r["n_agencies"]),
                   # ATOs the current export no longer carries, filled from FedRAMP's earlier data (marked *)
                   "legacy_atos": sum(len(r["kept_agencies"]) if r["track"] == "20x"
                                      else (r["n_agencies"] if "agency_authorizations" in r["legacy"] else 0)
                                      for r in cert)},
        "ambiguous": ambiguous,
        "pipeline_rows": pipeline_rows,
        "dual": dual,
        "adopters": adopters,
        "adopter_agencies": adopter_agencies,
        "rev5_since": stats([r for r in since if r["track"] == "Rev5"]),
        "assessors": assessor_table(tw_cert, pipeline + [r for r in ambiguous if r not in pipeline]),
        "nongrc_stats": stats([r for r in tw_cert if not r["grc"]]),
        "rev5_since_tag": share([r for r in since if r["track"] == "Rev5"], "grc_tag"),
        "tw_tag": share(tw_cert, "grc_tag"),
    }


# --------------------------------------------------------------------------
# Formatting helpers
# --------------------------------------------------------------------------

def trk(t: str) -> str:
    """Display name for a marketplace track label. The export calls the traditional track 'Rev5'."""
    return "Traditional" if t == "Rev5" else t


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def fmt_date(d: str) -> str:
    if not d:
        return "No date"
    return datetime.strptime(d, "%Y-%m-%d").strftime("%b %-d, %Y")


def fmt_month(m: str, short: bool = True) -> str:
    dt = datetime.strptime(m + "-01", "%Y-%m-%d")
    return dt.strftime("%b" if short else "%B %Y")


def pct(x) -> str:
    return "—" if x is None else f"{x:.0%}"


def dec(x) -> str:
    return "—" if x is None else f"{x:.2f}"


def words(n: int) -> str:
    small = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
             "eleven", "twelve"]
    return small[n] if 0 <= n < len(small) else f"{n:,}"


# --------------------------------------------------------------------------
# SVG figures
# --------------------------------------------------------------------------

def bar_chart(a: dict) -> str:
    data = a["monthly"]
    W, H = 760, 300
    ml, mr, mt, mb = 34, 8, 14, 40
    maxv = max([d["grc"] + d["other"] + d["agency"] for d in data] + [1])
    top = max(4, -(-maxv // 2) * 2)
    plot_w, plot_h = W - ml - mr, H - mt - mb
    band = plot_w / len(data)
    bw = min(30, band * 0.68)

    def y(v):
        return mt + plot_h - v / top * plot_h

    parts = [f'<svg class="bars" viewBox="0 0 {W} {H}" width="100%" role="img" '
             f'aria-labelledby="bars-title"><title id="bars-title">FedRAMP 20x certifications '
             f'per month, split by GRC vendors, other providers, and those with an agency ATO</title>']
    step = 2 if top <= 8 else max(1, top // 4)
    for v in range(0, top + 1, step):
        parts.append(f'<line x1="{ml}" x2="{W - mr}" y1="{y(v):.1f}" y2="{y(v):.1f}" class="gridline"/>'
                     f'<text x="{ml - 6}" y="{y(v):.1f}" dy="0.32em" text-anchor="end" class="tick">{v}</text>')
    every = max(1, -(-len(data) * 44 // plot_w))
    for i, d in enumerate(data):
        x = ml + i * band + (band - bw) / 2
        base = 0
        segs = [("grc", "seg-grc", "GRC / compliance vendors"),
                ("other", "seg-other", "Other providers"),
                ("agency", "seg-agency", "With an agency ATO")]
        tip_lines = [fmt_month(d["month"], short=False)]
        for key, cls, label in segs:
            v = d[key]
            tip_lines.append(f"{label}: {v}")
            if v:
                parts.append(f'<rect x="{x:.1f}" y="{y(base + v):.1f}" width="{bw:.1f}" '
                             f'height="{y(base) - y(base + v):.1f}" class="{cls}"/>')
            base += v
        if d["products"]:
            tip_lines.append("")
            tip_lines.extend(d["products"])
        parts.append(f'<rect x="{ml + i * band:.1f}" y="{mt}" width="{band:.1f}" height="{plot_h}" '
                     f'class="hit" tabindex="0"><title>{esc(chr(10).join(tip_lines))}</title></rect>')
        if i % every == 0:
            mo = d["month"]
            parts.append(f'<text x="{ml + i * band + band / 2:.1f}" y="{H - mb + 18}" '
                         f'text-anchor="middle" class="tick">{fmt_month(mo)}</text>')
            if mo.endswith("-01") or i == 0:
                parts.append(f'<text x="{ml + i * band + band / 2:.1f}" y="{H - mb + 33}" '
                             f'text-anchor="middle" class="tick yr">{mo[:4]}</text>')
    parts.append(f'<line x1="{ml}" x2="{W - mr}" y1="{y(0):.1f}" y2="{y(0):.1f}" class="axis"/>')
    parts.append("</svg>")
    return "".join(parts)


# --------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------

CSS = """
.wrap{max-width:1080px;margin:0 auto;padding:var(--s-6) max(20px,env(safe-area-inset-right,0px)) var(--s-7) max(20px,env(safe-area-inset-left,0px))}
/* Site navigation: mirrors the Bootstrap header on the rest of the site (css/style.css). */
.snav{background:linear-gradient(to bottom,#fff 0%,#fff 25%,#bdced7 100%);border-bottom:3px solid #455359;position:relative;z-index:50;font-family:"Fira Sans",sans-serif}
.snav-in{max-width:1140px;margin:0 auto;padding:0 12px;display:flex;align-items:center;min-height:93px}
.snav-brand{flex:none;margin-right:16px}
.snav-brand img{display:block;height:76px;width:auto}
.snav-list{list-style:none;margin:0;padding:0;display:flex;align-items:stretch}
.snav-list>li{position:relative;max-width:none}
.snav-list>li>a,.snav-list>li>button{display:flex;align-items:center;gap:7px;padding:34px 30px;font:700 20px/25px "Fira Sans",sans-serif;color:#455359;background:none;border:0;cursor:pointer;text-decoration:none}
.snav-list>li>a:hover,.snav-list>li>button:hover{color:#16556f}
.snav-list>li>button{position:relative}
.snav .chev{position:absolute;right:11px;top:50%;margin-top:-6px;transition:transform .15s}
.snav .menu{display:none;position:absolute;left:0;top:100%;min-width:220px;margin:3px 0 0;padding:0;list-style:none;background:#fff;box-shadow:0 5px 20px rgba(0,0,0,.25)}
.snav button[aria-expanded="true"]+.menu{display:block}
.snav .menu li+li{border-top:1px solid #ececec}
.snav .menu a{display:block;padding:7px 15px;font:600 15px/25px "Fira Sans",sans-serif;color:#455359;text-decoration:none}
.snav .menu a:hover{background:#f3f6f8;color:#16556f}
.snav-toggle{display:none;margin-left:auto;background:none;border:0;padding:8px;color:#455359;cursor:pointer}
@media (max-width:991px){.snav-list>li>a,.snav-list>li>button{font-size:18px;padding:34px 18px}.snav .chev{right:-1px}}
@media (max-width:767px){
  .snav-in{flex-wrap:wrap;min-height:72px}
  .snav-brand img{height:56px}
  .snav-toggle{display:block}
  .snav-list{display:none;flex-basis:100%;flex-direction:column;margin:0;padding-bottom:12px}
  .snav-toggle[aria-expanded="true"]+.snav-list{display:flex}
  .snav-list>li>a,.snav-list>li>button{padding:12px 12px;font-size:18px;width:100%}
  .snav .menu{position:static;box-shadow:none;margin:0 0 6px 12px;background:transparent}
  .snav .chev{position:static;margin:0}
}
.eyebrow{margin:0 0 var(--s-3)}
.lkup{margin-top:var(--s-5);background:var(--referent-fill);border:1px solid var(--rule);border-left:4px solid var(--referent);border-radius:10px;padding:var(--s-4) var(--s-5);display:grid;gap:var(--s-3)}
.lkup label{display:grid;gap:var(--s-1);max-width:none}
.lkup .lkup-q{font-size:var(--t-title);font-weight:600;line-height:1.25;color:var(--ink)}
.lkup .lkup-sub{font-size:var(--t-lede);color:var(--ink-soft)}
.lkup div{display:flex;gap:var(--s-2)}
@media (max-width:560px){.lkup{padding:var(--s-3) var(--s-4)}.lkup .lkup-q{font-size:19px}.lkup div{flex-direction:column}}
.lkup input{flex:1 1 auto;min-width:0;font:inherit;font-size:18px;padding:12px 14px;border:1px solid var(--rule-strong);border-radius:8px;background:var(--paper);color:var(--ink)}
.lkup button{font:inherit;font-size:17px;font-weight:600;padding:12px 22px;border:0;border-radius:8px;background:var(--referent);color:#fff;cursor:pointer;min-height:48px;white-space:nowrap}
h1{margin:0}
.lede{font-size:var(--t-lede);color:var(--ink-soft);margin:var(--s-4) 0 0;max-width:none}
.lede b{color:var(--ink);font-weight:600}
.intro{font-size:var(--t-lede);color:var(--ink-soft);margin:var(--s-4) 0 0;max-width:none}
.intro b{color:var(--ink);font-weight:600}
.meta{display:flex;flex-wrap:wrap;gap:var(--s-2) var(--s-5);margin-top:var(--s-4);padding-top:var(--s-3);border-top:1px solid var(--rule);font-size:var(--t-small);color:var(--ink-soft)}
.meta b{color:var(--ink);font-weight:600}
.figs{display:grid;gap:var(--s-4);grid-template-columns:repeat(2,minmax(0,1fr));margin-top:var(--s-5)}
@media (max-width:720px){.figs{grid-template-columns:1fr}}
.fig{background:var(--surface);border:1px solid var(--rule);border-radius:10px;padding:var(--s-4);min-width:0}
.fig.wide{grid-column:1/-1}
.fig h2{margin:0 0 var(--s-2)}
.fig .note{margin:0 0 var(--s-3);color:var(--ink-soft);font-size:var(--t-small);max-width:none}
.big{display:flex;flex-wrap:wrap;gap:var(--s-3) var(--s-5);align-items:flex-start;margin:var(--s-2) 0 var(--s-2)}
.big div{display:grid;gap:2px}
.big .num{font-size:var(--t-display);font-weight:600;line-height:1;letter-spacing:-0.02em}
.big .num.gap{color:var(--gap)}
.big .lbl{font-size:var(--t-small);color:var(--ink-soft);max-width:22ch}
.cls{display:grid;gap:var(--s-3);margin:var(--s-2) 0 0}
.cls-row{display:grid;grid-template-columns:minmax(8rem,12rem) 1fr 13rem;gap:var(--s-2) var(--s-4);align-items:center}
.cls-row.total{border-top:1px solid var(--rule);padding-top:var(--s-3)}
.cls-name{font-weight:600}
.cls-name small{display:block;font-weight:400;font-size:var(--t-small);color:var(--ink-soft)}
.track{height:28px;background:var(--gap-fill);border:1px solid var(--gap);border-radius:4px;position:relative;overflow:hidden}
.fill{position:absolute;inset:0 auto 0 0;background:var(--referent)}
.cls-val{display:flex;align-items:baseline;gap:var(--s-2);font-variant-numeric:tabular-nums}
.cls-val .pc{font-size:var(--t-title);font-weight:600;min-width:4.4ch;text-align:right}
.cls-val .pc.zero{color:var(--gap)}
.cls-val .of{font-size:var(--t-small);color:var(--ink-soft)}
@media (max-width:640px){.cls-row{grid-template-columns:1fr auto}.cls-row .track{grid-column:1/-1;grid-row:2}}
details.more{margin:var(--s-3) 0 0;border-top:1px solid var(--rule)}
details.more>summary{cursor:pointer;padding:var(--s-2) 0;font-size:var(--t-small);font-weight:600;color:var(--ink);list-style:none}
details.more>summary::-webkit-details-marker{display:none}
details.more>summary::before{content:"";display:inline-block;width:0;height:0;margin:0 .55em .1em 0;border-left:.4em solid currentColor;border-top:.3em solid transparent;border-bottom:.3em solid transparent;transition:transform .15s}
details.more[open]>summary::before{transform:rotate(90deg)}
details.more>summary:hover{color:var(--referent)}
#buyers .pn{color:var(--ink-soft);font-size:var(--t-micro);font-weight:400}
h3.sub{font-size:var(--t-body);margin:var(--s-4) 0 var(--s-2)}
.fill.grc{background:var(--gap)}
.track.grc{background:var(--manual-fill);border-color:var(--rule-strong)}
.cls-row.sep{border-top:1px solid var(--rule);padding-top:var(--s-3)}
td.ck{text-align:center;font-family:var(--mono)}
.tracks{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--s-4) var(--s-5);margin-top:var(--s-3)}
@media (max-width:720px){.tracks{grid-template-columns:1fr}}
.trk h3{margin:0 0 var(--s-1);font-size:var(--t-title)}
.trk .tot{display:flex;flex-wrap:wrap;gap:var(--s-1) var(--s-4);font-size:var(--t-small);color:var(--ink-soft);margin:0 0 var(--s-3);padding-bottom:var(--s-2);border-bottom:1px solid var(--rule-strong)}
.trk .tot b{font-size:var(--t-lede);color:var(--ink);font-weight:600}
.trk .tot b.zero{color:var(--gap)}
.prow{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px var(--s-3);padding:var(--s-2) 0;border-bottom:1px solid var(--rule)}
.prow .pn{font-weight:600;font-size:var(--t-small);min-width:0}
.prow .pn small{display:block;font-weight:400;color:var(--ink-soft)}
.prow .pc{font-variant-numeric:tabular-nums;font-weight:600;align-self:start}
.prow .pc.zero{color:var(--gap)}
.units{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:4px;min-height:14px}
.u{width:14px;height:14px;border-radius:3px;background:var(--referent)}
.u.none{width:auto;height:auto;background:none;border:0;font-size:var(--t-micro);font-family:var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--gap)}
.b-r5{fill:var(--referent)}
.b-20{fill:var(--gap)}
.gb .val{font-size:15px;font-weight:600;fill:var(--ink)}
.gb .val.zero{fill:var(--gap)}
.gb .glabel{font-size:13px;font-weight:600;fill:var(--ink)}
.gbwrap{margin-bottom:var(--s-5)}
.sbs{display:grid;gap:var(--s-3)}
.sb-row{display:grid;grid-template-columns:minmax(8rem,12rem) 1fr 13rem;gap:var(--s-2) var(--s-4);align-items:center}
.sb-row.total{border-top:1px solid var(--rule);padding-top:var(--s-3)}
.sb-track{min-width:0}
.sb{display:flex;gap:3px;height:34px}
.sb .seg{flex:1 1 0;border-radius:3px;min-width:0}
.sb .seg.has,.sb-has{fill:var(--referent);background:var(--referent)}
.sb .seg.none{background:var(--gap-fill);box-shadow:inset 0 0 0 1.5px var(--gap)}
.sb-none{fill:var(--gap-fill);stroke:var(--gap);stroke-width:1.5}
.sb-val{font-size:var(--t-small);color:var(--ink-soft);line-height:1.35}
.sb-val b{font-size:var(--t-title);color:var(--ink);font-weight:600;margin-right:4px}
.sb-val .zero{color:var(--gap);font-weight:600}
.sb-val small{display:block;font-size:var(--t-micro);font-family:var(--mono)}
@media (max-width:640px){.sb-row{grid-template-columns:1fr auto}.sb-row .sb-track{grid-column:1/-1;grid-row:2}}
.tl text{font-family:var(--sans)}
.tl .gridline{stroke:var(--grid);stroke-width:1}
.tl .today{stroke:var(--ink-soft);stroke-width:1;stroke-dasharray:2 3}
.tl .tick{fill:var(--ink-soft);font-size:11px}
.tl .tln{fill:var(--ink);font-size:12px}
.proc{fill:var(--manual)}
.tbc-c{fill:var(--referent)}
.tl text.tbc-v{fill:var(--ink)}
svg.tbc{min-width:640px}
.tcs{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:var(--s-3);margin:var(--s-3) 0 var(--s-4)}
@media (max-width:720px){.tcs{grid-template-columns:repeat(2,minmax(0,1fr))}}
.tc{display:grid;gap:4px;align-content:start;background:var(--paper);border:1px solid var(--rule);border-radius:8px;padding:var(--s-3)}
.tc-c{font-size:var(--t-small);color:var(--ink-soft)}
.tc-v{font-size:var(--t-display);font-weight:600;line-height:1;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.tc-v small{font-size:var(--t-lede);font-weight:600;margin-left:3px}
.tc-v .nd{font-size:var(--t-title);color:var(--ink-soft);font-weight:600}
.tc-s{font-size:var(--t-small);color:var(--ink-soft)}
.r5band{fill:var(--referent-fill)}
.r5med{stroke:var(--referent);stroke-width:2}
.tl .r5lab{fill:var(--referent);font-size:12px;font-weight:600}
.tl .r5sub{fill:var(--referent);font-size:11px}
.endpt{fill:var(--gap)}
.endpt.has{fill:var(--referent)}
.proc.pil{fill:var(--manual-fill);stroke:var(--manual);stroke-width:1}
.tl .tlg{fill:var(--ink);font-size:12px;font-weight:600;font-family:var(--mono);letter-spacing:.06em;text-transform:uppercase}
.tl .tlgl{stroke:var(--rule-strong);stroke-width:1}
.auth{fill:var(--ink)}
.tail{stroke:var(--gap);stroke-width:2;stroke-dasharray:5 4}
.tail-has{stroke:var(--referent);stroke-width:3}
.recert{stroke:var(--ink);stroke-width:2}
.tl .tlv{fill:var(--gap);font-size:11px;font-weight:600;paint-order:stroke;stroke:var(--surface);stroke-width:4px;stroke-linejoin:round}
.tl .tlv.has{fill:var(--referent)}
.tl .tlhit{fill:transparent}
.tl .tlr:hover .tlhit,.tl .tlr:focus .tlhit{fill:var(--ink);fill-opacity:.04}
.tl .tlr:focus{outline:none}
.scroll .tl{min-width:760px;display:block}
.stats3{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,12rem),1fr));gap:var(--s-3) var(--s-5);margin:var(--s-2) 0 var(--s-3)}
.stats3 div{display:grid;gap:2px;align-content:start}
.stats3 .num{font-size:var(--t-display);font-weight:600;line-height:1;letter-spacing:-.02em}
.stats3 .num small{font-size:var(--t-lede);font-weight:600;margin-left:3px}
.stats3 .num.gap{color:var(--gap)}
.stats3 .lbl{font-size:var(--t-small);color:var(--ink-soft)}
.legend{display:flex;flex-wrap:wrap;gap:var(--s-2) var(--s-4);font-size:var(--t-small);color:var(--ink-soft);margin:0 0 var(--s-3)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend svg{flex:none}
svg text{font-family:var(--sans)}
.scroll{overflow-x:auto}
.scroll .bars{min-width:560px;display:block}
.bars .gridline{stroke:var(--grid);stroke-width:1}
.bars .axis{stroke:var(--rule-strong);stroke-width:1}
.bars .tick{fill:var(--ink-soft);font-size:11px}
.bars .tick.yr{font-family:var(--mono)}
.seg-grc{fill:var(--gap)}
.seg-other{fill:var(--gap-fill);stroke:var(--gap);stroke-width:1}
.seg-agency{fill:var(--referent)}
.refs{display:grid;gap:6px;margin:var(--s-3) 0}
.ref{display:grid;grid-template-columns:minmax(9rem,15rem) 1fr 3rem;gap:var(--s-3);align-items:center;font-size:var(--t-small)}
.ref-t{height:16px;background:var(--grid);border-radius:3px;overflow:hidden}
.ref-t span{display:block;height:100%;background:var(--referent);border-radius:3px}
.ref-v{font-variant-numeric:tabular-nums;font-weight:600}
.ref.zero .ref-k,.ref.zero .ref-v{color:var(--gap);font-weight:600}
.ref.zero .ref-t{background:var(--gap-fill);box-shadow:inset 0 0 0 1px var(--gap)}
@media (max-width:560px){.ref{grid-template-columns:1fr 2.5rem;gap:2px var(--s-2)}.ref-t{grid-column:1/-1;grid-row:2}}
.asr-c{fill:var(--referent)}
.asr-p{fill:var(--referent-fill);stroke:var(--referent);stroke-width:1}
.asr-none{fill:var(--gap-fill);stroke:var(--gap);stroke-width:1}
.tl text.asr-v{fill:var(--ink-soft);font-size:12px}
.tl text.asr-none-l{fill:var(--gap);font-weight:600}
svg.asr{min-width:640px}
.bars .hit{fill:transparent}
.bars .hit:hover,.bars .hit:focus{fill:var(--ink);fill-opacity:.05;outline:none}
.tbl{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:var(--t-small);background:var(--surface)}
th{text-align:left;font-weight:600;color:var(--ink-soft);border-bottom:1px solid var(--rule-strong);padding:var(--s-2) var(--s-2);vertical-align:bottom}
td{border-bottom:1px solid var(--rule);padding:var(--s-2) var(--s-2);vertical-align:top}
td.n,th.n{text-align:right;white-space:nowrap}
td.zero{color:var(--gap);font-weight:600}
td.small{font-size:var(--t-small);color:var(--ink-soft)}
tr.grp td{font-weight:600;color:var(--ink);border-bottom-color:var(--rule-strong);padding-top:var(--s-3)}
.lg{color:inherit;text-decoration:none;font-weight:600;margin-left:1px;vertical-align:super;font-size:.75em;line-height:0}
.tag{font-family:var(--mono);font-size:var(--t-micro);letter-spacing:.06em;text-transform:uppercase;border:1px solid currentColor;border-radius:4px;padding:1px 6px;white-space:nowrap}
.tag.grc{color:var(--gap)}
.tag.ag{color:var(--referent)}
.list{max-height:34rem;overflow:auto;border:1px solid var(--rule);border-radius:6px}
.list th{position:sticky;top:0;background:var(--surface);z-index:1}
[data-filter] table{min-width:640px}
[data-filter] .hide-sm{display:table-cell}
[data-filter] td.small{min-width:20rem}
[data-filter] td[data-v*="|"]{min-width:12rem}
.fbar{display:flex;flex-wrap:wrap;align-items:center;gap:var(--s-2) var(--s-3);margin:var(--s-3) 0 var(--s-2);font-size:var(--t-small);color:var(--ink-soft)}
.fbar button{font:inherit;color:var(--ink);background:var(--surface);border:1px solid var(--rule-strong);border-radius:4px;padding:2px 10px;cursor:pointer}
.fbar button[hidden]{display:none}
th .flt{display:block;width:100%;min-width:4.5rem;margin-top:var(--s-1);font:inherit;font-weight:400;font-size:var(--t-micro);color:var(--ink);background:var(--surface);border:1px solid var(--rule-strong);border-radius:4px;padding:2px 4px}
th.n .flt{text-align:left}
th .flt.on{border-color:var(--ink);font-weight:600}
th .flt.srt{min-width:8.5rem}
a.card-lk{color:inherit;text-decoration:underline;text-decoration-color:var(--rule-strong);text-underline-offset:2px}
a.card-lk:hover{text-decoration-color:currentColor}
.hist-btn{margin-top:var(--s-1);font:inherit;font-size:var(--t-micro);font-family:var(--mono);letter-spacing:.04em;color:var(--ink);background:var(--surface);border:1px solid var(--rule-strong);border-radius:4px;padding:1px 8px;cursor:pointer}
.hist-btn::after{content:" ▸"}
.hist-btn[aria-expanded="true"]::after{content:" ▾"}
tr.hist>td{background:var(--bg,transparent);padding:var(--s-3)}
.hist-body{position:sticky;left:0;max-width:calc(100vw - 7rem)}
.hist-body p{margin:0 0 var(--s-2)}
.hist-body h4{margin:0 0 var(--s-1);font-size:var(--t-small);font-weight:600}
.hist-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:var(--s-4)}
@media (max-width:760px){.hist-grid{grid-template-columns:1fr}}
.hist-t{font-size:var(--t-micro)}
.hist-t td,.hist-t th{padding:2px var(--s-2)}
.hist-body .abs{color:var(--ink-soft);font-style:italic}
.hist-body ul.ev{margin:0;padding-left:1rem;font-size:var(--t-micro);display:grid;gap:2px}
.hist-body .d{font-family:var(--mono)}
.hist-body .src{font-size:var(--t-micro);color:var(--ink-soft);margin-top:var(--s-2)}
section.read{margin-top:var(--s-6)}
section.read h2{margin:0 0 var(--s-3)}
section.read ul{margin:0;padding-left:1.1rem;display:grid;gap:var(--s-2);color:var(--ink-soft)}
section.read li b{color:var(--ink);font-weight:600}
footer{margin-top:var(--s-6);padding-top:var(--s-3);border-top:1px solid var(--rule);font-size:var(--t-small);color:var(--ink-soft);display:flex;flex-wrap:wrap;gap:var(--s-2) var(--s-5)}
footer a{color:var(--ink-soft)}
@media (max-width:640px){.hide-sm{display:none}[data-filter] .hide-sm{display:table-cell}}
"""


def timeline_chart(a: dict) -> str:
    rows = a["tl_rows"]
    if not rows:
        return "<p>No 20x products have both a start and a certification date in their status history.</p>"
    tm = a["timing"]
    groups = [("Open 20x", [d for d in rows if not d["r"]["pilot"]]),
              ("20x Pilot · invitation-only", [d for d in rows if d["r"]["pilot"]])]
    groups = [g for g in groups if g[1]]
    W, rh, gh, ml, mr, mt, mb = 1000, 24, 30, 220, 118, 52, 44
    H = mt + rh * len(rows) + gh * len(groups) + mb
    top_days = max([d["elapsed"] for d in rows] + [tm["rev5_q3"] or 0])
    top_days = int(-(-top_days // 90) * 90)
    xw = W - ml - mr

    def x(v):
        return ml + v / top_days * xw

    out = [f'<svg class="tl" viewBox="0 0 {W} {H}" width="100%" role="img" aria-labelledby="tl-t">'
           f'<title id="tl-t">Days since each 20x product entered the process: time to certification, then time '
           f'without an agency, against the usual traditional FedRAMP time to an agency-backed authorization</title>']
    if tm["rev5_q1"] is not None:
        x1, x3 = x(tm["rev5_q1"]), x(tm["rev5_q3"])
        out.append(f'<rect x="{x1:.1f}" y="{mt - 8}" width="{x3 - x1:.1f}" height="{H - mb - mt + 8}" class="r5band"/>')
    if tm["rev5_median"] is not None:
        xm = x(tm["rev5_median"])
        out.append(f'<line x1="{xm:.1f}" x2="{xm:.1f}" y1="{mt - 8}" y2="{H - mb}" class="r5med"/>'
                   f'<text x="{xm:.1f}" y="{mt - 30}" text-anchor="middle" class="r5lab">Traditional median: {round(tm["rev5_median"])} days</text>'
                   f'<text x="{xm:.1f}" y="{mt - 17}" text-anchor="middle" class="r5sub">to an authorization with an agency behind it</text>')
    for v in range(0, top_days + 1, 90):
        out.append(f'<line x1="{x(v):.1f}" x2="{x(v):.1f}" y1="{mt - 8}" y2="{H - mb}" class="gridline"/>')
    layout, yy = [], mt
    for gname, gl in groups:
        layout.append(("hdr", gname, yy)); yy += gh
        for d in gl:
            layout.append(("row", d, yy)); yy += rh
    for kind, d, top in layout:
        if kind == "hdr":
            out.append(f'<text x="0" y="{top + gh - 9:.1f}" class="tlg">{esc(d)}</text>'
                       f'<line x1="0" x2="{W}" y1="{top + gh - 2:.1f}" y2="{top + gh - 2:.1f}" class="tlgl"/>')
            continue
        r = d["r"]
        pilot = r["pilot"]
        cy = top + rh / 2
        xa, xe = x(d["to_auth"]), x(d["elapsed"])
        has = r["n_agencies"] > 0
        tip = (f'{r["product"]} ({r["csp"]}). Entered the process {fmt_date(d["start"])}; certified after '
               f'{d["to_auth"]} days ({fmt_date(d["auth"])}). {d["elapsed"]} days since entering. '
               + (f'Agency ATOs: {", ".join(r["agencies"])}.' if has else 'No agency ATO.')
               + (f' Listing re-certified {", ".join(fmt_date(z) for z in d["recert"])}.' if d["recert"] else ""))
        name = r["product"] if len(r["product"]) <= 30 else r["product"][:29] + "…"
        out.append(f'<g class="tlr{" has" if has else ""}" tabindex="0"><title>{esc(tip)}</title>'
                   f'<rect x="0" y="{cy - rh / 2:.1f}" width="{W}" height="{rh}" class="tlhit"/>'
                   f'<text x="{ml - 10}" y="{cy:.1f}" dy="0.32em" text-anchor="end" class="tln">{esc(name)}</text>'
                   f'<line x1="{xa:.1f}" x2="{xe:.1f}" y1="{cy:.1f}" y2="{cy:.1f}" class="{"tail-has" if has else "tail"}"/>'
                   f'<rect x="{ml:.1f}" y="{cy - 5:.1f}" width="{max(xa - ml, 2):.1f}" height="10" rx="2" class="{"proc pil" if pilot else "proc"}"/>'
                   f'<circle cx="{xa:.1f}" cy="{cy:.1f}" r="4.5" class="auth"/>'
                   f'<circle cx="{xe:.1f}" cy="{cy:.1f}" r="2.5" class="{"endpt has" if has else "endpt"}"/>')
        for z in d["recert"]:
            xz = x(days_between(d["start"], z))
            out.append(f'<line x1="{xz:.1f}" x2="{xz:.1f}" y1="{cy - 7:.1f}" y2="{cy + 7:.1f}" class="recert"/>')
        lab = (f'{len(r["agencies"])} agency ATO' + ("" if len(r["agencies"]) == 1 else "s")) if has else f'{d["elapsed"]} days, no agency'
        out.append(f'<text x="{max(xe, x(top_days * 0.0)) + 8:.1f}" y="{cy:.1f}" dy="0.32em" class="{"tlv has" if has else "tlv"}">{lab}</text></g>')
    for v in range(0, top_days + 1, 90):
        out.append(f'<text x="{x(v):.1f}" y="{H - mb + 16}" text-anchor="middle" class="tick">{v}</text>')
    out.append(f'<text x="{ml + xw / 2:.1f}" y="{H - mb + 34}" text-anchor="middle" class="tick">Days since entering the process</text>')
    out.append("</svg>")
    return "".join(out)


def time_by_class(a: dict, digest: str) -> str:
    """Days from entering the 20x process to the first FedRAMP Certification, for 2026-program listings, by class.
    Same clock as the timeline and the carousel: a listing's first event on the 20x track (timeline())."""
    rows = [d for d in a["tl_rows"] if not d["r"]["pilot"]]
    if not rows:
        return ""
    by = {c: [d for d in rows if d["r"]["tl"]["first_class"] == f"Class {c}"] for c in "ABCD"}

    def med(xs):
        xs = sorted(xs)
        m = len(xs) // 2
        return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2
    fmt_n = lambda v: f"{v:g}"
    cards = ""
    for c in "ABCD":
        ds = by[c]
        ups = [(d, g) for d in rows for g in d["r"]["tl"]["later_grants"] if g[1] == f"Class {c}"]
        if ds:
            xs = [d["to_auth"] for d in ds]
            big = f'{fmt_n(med(xs))}<small>days</small>'
            sub = f'median of {len(ds)} certifications, range {min(xs)}–{max(xs)}' if len(ds) > 1 else "1 certification"
            conv = [d for d in ds if d["r"]["tl"]["converted"]]
            if conv:
                sub += (f'; {len(conv)} converted from traditional status' if len(conv) > 1
                        else f'; {esc(conv[0]["r"]["product"])} converted from traditional status')
        else:
            big, sub = '<span class="nd">None yet</span>', f"no listing certified at Class {c} yet"
        if ups:
            sub += "; " + "; ".join(f'{esc(d["r"]["product"])} was certified at {esc(g[1])} {(date.fromisoformat(g[0]) - date.fromisoformat(d["auth"])).days} '
                                    f'days after its {esc(d["r"]["tl"]["first_class"])} certification' for d, g in ups)
        cards += f'<div class="tc"><span class="tc-c">Class {c}</span><span class="tc-v">{big}</span><span class="tc-s">{sub}</span></div>'

    # one bar per listing, fastest at the top, with the median marked
    rs = sorted(rows, key=lambda d: (d["to_auth"], d["r"]["product"]))
    m = med([d["to_auth"] for d in by["A"]] or [d["to_auth"] for d in rs])
    m_lbl = "Class A median" if by["A"] else "median"
    top = max(d["to_auth"] for d in rs)
    top = int(-(-top // 30) * 30)
    W, rh, ml, mr, mt, mb = 1000, 22, 260, 70, 26, 40
    H = mt + rh * len(rs) + mb
    x = lambda v: ml + v / top * (W - ml - mr)
    out = [f'<svg class="tl tbc" viewBox="0 0 {W} {H}" width="100%" role="img" aria-labelledby="tbc-t">'
           f'<title id="tbc-t">Days from entering the 20x process to FedRAMP Certification, each 2026-program listing, fastest first</title>']
    for v in range(0, top + 1, 30):
        out.append(f'<line x1="{x(v):.1f}" x2="{x(v):.1f}" y1="{mt}" y2="{H - mb}" class="gridline"/>'
                   f'<text x="{x(v):.1f}" y="{H - mb + 16}" text-anchor="middle" class="tick">{v}</text>')
    for i, d in enumerate(rs):
        cy = mt + rh * i + rh / 2
        cls = d["r"]["tl"]["first_class"].replace("Class ", "")
        name = d["r"]["product"] if len(d["r"]["product"]) <= 34 else d["r"]["product"][:33] + "…"
        tip = (f'{d["r"]["product"]}: {d["to_auth"]} days, {fmt_date(d["start"])} to {fmt_date(d["auth"])}, '
               f'{d["r"]["tl"]["first_class"] or "class not recorded"}' + (", converted from traditional status" if d["r"]["tl"]["converted"] else ""))
        out.append(f'<g><title>{esc(tip)}</title>'
                   f'<text x="{ml - 10}" y="{cy:.1f}" dy="0.32em" text-anchor="end" class="tln">{esc(name)}</text>'
                   f'<rect x="{ml}" y="{cy - 7:.1f}" width="{max(x(d["to_auth"]) - ml, 2):.1f}" height="14" rx="2" class="{"tbc-c" if cls == "C" else "proc"}"/>'
                   f'<text x="{x(d["to_auth"]) + 6:.1f}" y="{cy:.1f}" dy="0.32em" class="tlv tbc-v">{d["to_auth"]}{"" if cls == "A" else " · " + cls}</text></g>')
    out.append(f'<line x1="{x(m):.1f}" x2="{x(m):.1f}" y1="{mt - 4}" y2="{H - mb}" class="today"/>'
               f'<text x="{x(m) + 4:.1f}" y="{mt - 10}" class="tick">{m_lbl} {fmt_n(m)}</text>'
               f'<text x="{ml + (W - ml - mr) / 2:.1f}" y="{H - 2}" text-anchor="middle" class="tick">Days from entering the 20x process to FedRAMP Certification</text></svg>')
    n_c = len(by["C"])
    return f"""<section class="fig wide" id="time-by-class">
      <h2>How long 20x certification takes, by class</h2>
      <p class="note">Days from the day a 2026-program listing entered the 20x process to its first FedRAMP Certification, the same clock as the timeline above. {len(rows)} listings have both dates; the pilot is left out. Bars are Class A unless marked{"; the Class C bar is marked C" if n_c == 1 else ""}.</p>
      <div class="tcs">{cards}</div>
      <div class="scroll">{"".join(out)}</div>
      <p class="note" style="margin-top:var(--s-3)">Dates are as FedRAMP's status history records them. Some In Process dates were entered after the fact, and some Initial Implementation entries were later deleted, so a listing's clock starts at its earliest 20x event still on record. A listing that entered 20x from traditional status (Legacy FedRAMP Ready) is counted from its first 20x event, not from its traditional history.</p>
      {prov(a, digest, f"status history of {len(rows)} 2026-program 20x listings with FedRAMP Certified status")}
    </section>
"""


def assessor_chart(at: dict) -> str:
    """One bar per recognized 3PAO: certified 20x products (solid) and 20x listings in process naming it
    (light), largest combined count first; then certified products with no recognized assessor."""
    rows = at["rows"]
    if not rows:
        return ""
    ua = at["unassessed"]
    top = max([len(d["auth"]) + len(d["proc"]) for d in rows] + [len(ua)]) or 1
    W, rh, ml, mr, mt, mb = 1000, 24, 300, 190, 8, 8
    n_rows = len(rows) + (1 if ua else 0)
    H = mt + rh * n_rows + (14 if ua else 0) + mb
    unit = (W - ml - mr) / top
    who = lambda ps: "; ".join(f'{r["csp"]} — {r["product"]}' for r in ps)
    out = [f'<svg class="tl asr" viewBox="0 0 {W} {H}" width="100%" role="img" aria-labelledby="asr-t">'
           f'<title id="asr-t">Certified and in-process 20x listings naming each recognized 3PAO</title>']
    y = mt
    for d in rows:
        a_, p_ = len(d["auth"]), len(d["proc"])
        cy = y + rh / 2
        tip = (f'{d["label"]}: {a_} certified' + (f' ({who(d["auth"])})' if a_ else "")
               + f'; {p_} in process' + (f' ({who(d["proc"])})' if p_ else ""))
        val = (f'{a_} certified' if a_ else "none certified") + (f' · {p_} in process' if p_ else "")
        out.append(f'<g tabindex="0"><title>{esc(tip)}</title>'
                   f'<text x="{ml - 10}" y="{cy:.1f}" dy="0.32em" text-anchor="end" class="tln">{esc(d["label"])}</text>'
                   + (f'<rect x="{ml}" y="{cy - 8:.1f}" width="{a_ * unit:.1f}" height="16" rx="2" class="asr-c"/>' if a_ else "")
                   + (f'<rect x="{ml + a_ * unit:.1f}" y="{cy - 8:.1f}" width="{p_ * unit:.1f}" height="16" rx="2" class="asr-p"/>' if p_ else "")
                   + f'<text x="{ml + (a_ + p_) * unit + 8:.1f}" y="{cy:.1f}" dy="0.32em" class="asr-v">{esc(val)}</text></g>')
        y += rh
    if ua:
        y += 14
        cy = y + rh / 2
        out.append(f'<line x1="{ml - 290}" x2="{W}" y1="{y - 7}" y2="{y - 7}" class="gridline"/>'
                   f'<g tabindex="0"><title>{esc("No recognized assessor: " + who(ua))}</title>'
                   f'<text x="{ml - 10}" y="{cy:.1f}" dy="0.32em" text-anchor="end" class="tln asr-none-l">No recognized assessor</text>'
                   f'<rect x="{ml}" y="{cy - 8:.1f}" width="{len(ua) * unit:.1f}" height="16" rx="2" class="asr-none"/>'
                   f'<text x="{ml + len(ua) * unit + 8:.1f}" y="{cy:.1f}" dy="0.32em" class="asr-v">{len(ua)} certified</text></g>')
    out.append("</svg>")
    return "".join(out)


def days_between(a_: str, b_: str) -> int:
    return (date.fromisoformat(b_) - date.fromisoformat(a_)).days


def legacy_mark(n: int, a: dict) -> str:
    """Asterisk on a traditional ATO count that includes ATOs from the frozen legacy record."""
    if not n or not a.get("legacy"):
        return ""
    t = f'{n} of these from the {fmt_date(a["legacy"]["date"])} export'
    return f'<a class="lg" href="#legacy-fields" title="{esc(t)}" aria-label="{esc(t)}">*</a>'


def legend_swatch(kind: str) -> str:
    if kind == "tl-proc":
        return '<svg width="22" height="12" aria-hidden="true"><rect x="1" y="1" width="20" height="10" rx="2" class="proc"/></svg>'
    if kind == "tl-band":
        return '<svg width="22" height="14" aria-hidden="true"><rect x="1" y="1" width="20" height="12" class="r5band"/><line x1="11" x2="11" y1="0" y2="14" class="r5med"/></svg>'
    if kind == "tl-pil":
        return '<svg width="22" height="12" aria-hidden="true"><rect x="1" y="1" width="20" height="10" rx="2" class="proc pil"/></svg>'
    if kind == "tl-auth":
        return '<svg width="12" height="12" aria-hidden="true"><circle cx="6" cy="6" r="4.5" class="auth"/></svg>'
    if kind == "tl-tail":
        return '<svg width="26" height="12" aria-hidden="true"><line x1="1" x2="25" y1="6" y2="6" class="tail"/></svg>'
    if kind == "tl-has":
        return '<svg width="26" height="12" aria-hidden="true"><line x1="1" x2="25" y1="6" y2="6" class="tail-has"/></svg>'
    if kind == "tl-recert":
        return '<svg width="10" height="14" aria-hidden="true"><line x1="5" x2="5" y1="0" y2="14" class="recert"/></svg>'
    return (f'<svg width="14" height="14" aria-hidden="true"><rect x="1" y="1" width="12" height="12" '
            f'class="{kind}"/></svg>')


def fold(summary: str, inner: str) -> str:
    """Long tables and lists start collapsed; the figure's headline numbers and chart stay visible."""
    return f'<details class="more"><summary>{summary}</summary>{inner}</details>'


def sam_section(sam: dict | None) -> str:
    """What agencies are requiring: every framework and level named in SAM.gov notices since 20x Moderate
    became obtainable, most often named first, with FedRAMP 20x always listed even at zero."""
    if not sam or not sam.get("ok") or not sam.get("refs"):
        return ""
    since = fmt_date(sam["since"])
    refs = sorted(sam["refs"].items(), key=lambda kv: (kv[0] == "FedRAMP 20x", -kv[1], kv[0]))
    top = max(v for _, v in refs) or 1
    bars = "".join(
        f'<div class="ref{" zero" if v == 0 else ""}"><span class="ref-k">{esc(k)}</span>'
        f'<span class="ref-t"><span style="width:{v / top * 100:.2f}%"></span></span>'
        f'<span class="ref-v">{v}</span></div>' for k, v in refs)
    return f"""<section class="fig wide" id="buyers">
      <h2>What agencies are requiring</h2>
      <p class="note">What SAM.gov contract notices posted since {since}, when 20x became obtainable at Moderate, name as a requirement. The latest notice in the data was posted {fmt_date(sam["last"])}. Each bar counts opportunities (a solicitation and its amendments) whose notice text names it; one opportunity can name several. {sam["sig"]} opportunities name at least one.</p>
      <div class="refs" role="list">{bars}</div>
      <p class="note" style="margin-top:var(--s-3)">This is what agencies write into solicitations, not what they have authorized. Only the notice text is searched; requirements that appear only in attachments are not captured. <a href="/fedramp-solicitations/">Every opportunity, the wording used and the full method</a></p>
      <div class="prov"><span><b>Source</b> SAM.gov Contract Opportunities, data generated {fmt_date(sam["as_of"])}</span><span><b>Basis</b> {sam["sig"]} opportunities naming FedRAMP, a DoD impact level or FISMA, posted {since} to {fmt_date(sam["last"])}</span></div>
    </section>
"""


def prov(a: dict, digest: str, basis: str) -> str:
    return (f'<div class="prov"><span><b>Source</b> FedRAMP Marketplace export, {fmt_date(a["snapshot"])}</span>'
            f'<span><b>Basis</b> {esc(basis)}</span>'
            f'<span><b>sha256</b> {digest[:12]}</span></div>')


# --------------------------------------------------------------------------
# Site navigation, copied from the homepage so this page never drifts
# --------------------------------------------------------------------------

FALLBACK_NAV = [
    ("Frameworks", [("NIST SP 800-171", "/nist-800-171.html"), ("FedRAMP", "/fedramp.html"),
                    ("GovRAMP", "/govramp.html")]),
    ("Practice", [("Compliance as Infrastructure", "/compliance-as-infrastructure.html"),
                  ("Services", "/services.html"), ("About Us", "/about_us.html"), ("FAQs", "/faqs.html")]),
    ("Research", "/research"),
    ("Blog", "/blog.html"),
    ("Contact", "mailto:contact@archstonesecurity.com"),
]


def read_nav(path: Path | None) -> list:
    """Top-level items of the homepage's Bootstrap navbar: (label, href) or (label, [(label, href), ...])."""
    if not path or not path.exists():
        return FALLBACK_NAV
    src = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r'<ul class="navbar-nav[^"]*">(.*?)</ul>\s*</div>\s*</nav>', src, re.S)
    if not m:
        print("build_page: nav not found in homepage; using fallback", file=sys.stderr)
        return FALLBACK_NAV
    body, items, i = m.group(1), [], 0
    clean = lambda t: html.unescape(re.sub(r"<[^>]+>|\s+", " ", t)).strip()
    # Walk top-level <li> elements, tracking nesting so dropdown children stay with their parent.
    for top in re.finditer(r'<li class="nav-item( dropdown)?">(.*?)</li>(?=\s*(?:<li class="nav-item|$))', body, re.S):
        inner = top.group(2)
        if top.group(1):
            label = clean(re.search(r'<a[^>]*dropdown-toggle[^>]*>(.*?)</a>', inner, re.S).group(1))
            kids = [(clean(t), h) for h, t in re.findall(r'<a class="dropdown-item"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', inner, re.S)]
            items.append((label, kids))
        else:
            a = re.search(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', inner, re.S)
            items.append((clean(a.group(2)), a.group(1)))
    return items or FALLBACK_NAV


def render_nav(items: list) -> str:
    chev = ('<svg class="chev" width="12" height="12" viewBox="0 0 10 10" aria-hidden="true">'
            '<path d="M2 3.5 5 6.5 8 3.5" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>')
    lis = []
    for n, (label, target) in enumerate(items):
        if isinstance(target, list):
            kids = "".join(f'<li><a href="{esc(h)}">{esc(t)}</a></li>' for t, h in target)
            lis.append(f'<li class="dd"><button type="button" aria-expanded="false" aria-controls="snav-m{n}">'
                       f'{esc(label)}{chev}</button><ul id="snav-m{n}" class="menu">{kids}</ul></li>')
        else:
            lis.append(f'<li><a href="{esc(target)}">{esc(label)}</a></li>')
    return f"""<header class="snav">
  <div class="snav-in">
    <a class="snav-brand" href="/"><img src="/images/logo-1200.png" alt="Archstone Security" width="270" height="76"></a>
    <button type="button" class="snav-toggle" aria-expanded="false" aria-controls="snav-list" aria-label="Toggle navigation">
      <svg width="24" height="18" viewBox="0 0 24 18" aria-hidden="true"><path d="M0 1h24M0 9h24M0 17h24" stroke="currentColor" stroke-width="2"/></svg>
    </button>
    <ul class="snav-list" id="snav-list">{"".join(lis)}</ul>
  </div>
</header>"""


NAV_JS = """<script>
(function () {
  var nav = document.querySelector('.snav');
  if (!nav) return;
  var toggle = nav.querySelector('.snav-toggle');
  var dds = Array.prototype.slice.call(nav.querySelectorAll('.dd > button'));
  function closeAll(except) {
    dds.forEach(function (b) { if (b !== except) b.setAttribute('aria-expanded', 'false'); });
  }
  dds.forEach(function (b) {
    b.addEventListener('click', function (e) {
      e.stopPropagation();
      var open = b.getAttribute('aria-expanded') === 'true';
      closeAll(b);
      b.setAttribute('aria-expanded', open ? 'false' : 'true');
    });
  });
  toggle.addEventListener('click', function () {
    var open = toggle.getAttribute('aria-expanded') === 'true';
    toggle.setAttribute('aria-expanded', open ? 'false' : 'true');
    if (open) closeAll();
  });
  document.addEventListener('click', function () { closeAll(); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeAll(); });
})();
</script>"""


def render(a: dict, digest: str, built: str, nav_items: list | None = None) -> str:
    nav_html = render_nav(nav_items or FALLBACK_NAV)
    tw, grc = a["tw_stats"], a["grc_stats"]
    dated = len(a["tw_dated"])
    dated_with = sum(1 for r in a["tw_dated"] if r["n_agencies"])
    h1 = "FedRAMP 20x agency adoption, by the numbers."
    shared = [ag for ag, c in a["adopter_agencies"].items() if c == len(a["adopters"]) and c > 1]

    xk = a.get("x20_kept") or {}
    kept_mark = ('<a class="lg" href="#kept-20x-atos" title="Includes agency ATOs FedRAMP no longer publishes">*</a>'
                 if xk.get("atos") else "")
    now_txt = (f' (today\'s export shows {words(xk["published_with"])})' if xk.get("atos") and xk.get("published_with") != tw["with"] else "")
    lede = (f'FedRAMP has granted <b>{tw["n"]} 20x certifications</b> in the {a["days"]} days since '
            f'the first, on {fmt_date(a["first"])}. <b>{tw["with"]} of them</b>{kept_mark} have ever had an agency '
            f'ATO on record from anyone other than the FedRAMP PMO{now_txt}. Of the {grc["n"]} held by GRC and compliance-automation vendors, '
            f'<b>{words(grc["with"])} {"has" if grc["with"] == 1 else "have"} an agency customer</b>.')

    # Timeline title: only claim "doesn't shorten" while most waiting pilots are past the traditional median.
    tm = a["timing"]
    if tm["pilot_wait_n"] and tm["pilot_past_rev5"] * 2 > tm["pilot_wait_n"]:
        tl_title = ("20x changes where in the process certification is granted "
                    "but doesn't shorten the adoption timeline.")
    else:
        tl_title = "How long 20x takes to reach an agency."

    # Intro blurb: GRC over-representation, the skew, AI adoption, and the counterweight.
    ng, ttag, rtag = a["nongrc_stats"], a["tw_tag"], a["rev5_since_tag"]
    r5grc = a["grc_by_track"]["Rev5"]
    r5grc_with = sum(1 for r in r5grc if r["n_agencies"])
    intro = []
    # Does setting GRC vendors aside actually raise the share? Only then do the figures "understate" it.
    # (Dec 10, 2026: Paramify's USDA ATO brought the two shares level, and the old wording claimed a
    # difference that wasn't there.)
    ng_up = (grc["n"] and ng["share"] is not None and tw["share"] is not None
             and pct(ng["share"]) != pct(tw["share"]) and ng["share"] > tw["share"])
    if grc["n"]:
        intro.append(
            f'{"Those figures understate the program. " if ng_up else ""}GRC and compliance-automation vendors are heavily '
            f'over-represented: they hold <b>{grc["n"]} of the {tw["n"]}</b> 20x certifications ({pct(grc["n"] / tw["n"])}). '
            f'By the category providers choose for their own listings, GRC tools are {pct(ttag["share"])} of 20x '
            f'certifications against {pct(rtag["share"])} of traditional FedRAMP authorizations issued over the same period.')
        if grc["with"] == 0:
            have = (f'all {len(r5grc)} GRC products' if r5grc_with == len(r5grc)
                    else f'{r5grc_with} of the {len(r5grc)} GRC products')
            agencies_buy = (f' Agencies do buy GRC tools — {have} authorized the traditional way have an agency '
                            f'behind them — just not through 20x, where the wave of GRC listings tracks vendors '
                            f'selling 20x readiness more than agency demand.' if r5grc else "")
            intro.append(f'None of those {grc["n"]} has an agency customer.{agencies_buy}')
        if ng_up:
            vs = f', not {pct(tw["share"])}'
        elif ng["share"] is not None and tw["share"] is not None and pct(ng["share"]) == pct(tw["share"]):
            vs = ', the same share as the program overall'
        else:
            vs = f', lower than the {pct(tw["share"])} overall'
        intro.append(f'Set the GRC vendors aside and <b>{ng["with"]} of the remaining {ng["n"]}</b> have an agency '
                     f'({pct(ng["share"])}){vs}.')
    if a["adopters"]:
        ai_ad = [r for r in a["adopters"] if r["ai"]]
        names = [r["product"] for r in sorted(a["adopters"], key=lambda r: r["date"] or "9999")]
        names_txt = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        n_ag = len(a["adopter_agencies"])
        narrow = (f' It is narrow: {words(n_ag)} {"agency" if n_ag == 1 else "agencies"}'
                  + (f', one of them on all {words(len(names))}.' if len(names) > 1 and shared else '.'))
        if len(ai_ad) == len(a["adopters"]):
            intro.append(f'The adoption 20x does have is AI platforms: {esc(names_txt)}.{narrow}')
        elif ai_ad:
            intro.append(f'{len(ai_ad)} of the {len(names)} products with an agency are AI platforms.{narrow}')
    if grc["n"] and ng["share"] is not None and ng["share"] < 0.5:
        intro.append(f'Even at {pct(ng["share"])}, 20x remains far from the traditional path, where every '
                     f'agency-path authorization starts with a sponsor.')
    intro_html = f'<p class="intro">{" ".join(intro)}</p>' if intro else ""
    drops = a.get("dropped_atos") or []
    if drops:
        by_ag: dict[str, list[str]] = defaultdict(list)
        for d in drops:
            by_ag[d["agency"]].append(d["product"])
        def joined(xs):
            xs = sorted(set(xs))
            return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " and " + xs[-1]
        parts = [f'{esc(ag)} on {esc(joined(ps))}' for ag, ps in sorted(by_ag.items())]
        last = max(d["last"] for d in drops)
        n = len(drops)
        intro_html += (f'\n  <p class="intro" id="dropped-atos"><b>{words(n).capitalize()} agency '
                       f'{"ATO" if n == 1 else "ATOs"} on 20x products {"is" if n == 1 else "are"} no longer listed.</b> '
                       f'The marketplace showed {"it" if n == 1 else "them"} through {fmt_date(last)}: '
                       f'{"; ".join(parts)}. {"It is" if n == 1 else "They are"} absent from every export since, '
                       f'while the products remain certified. The marketplace gives no reason. The counts on this '
                       f'page use the current export.</p>')

    # Products authorized on both tracks, folded into the objections section.
    dual_txt = ""
    if a["dual"]:
        bits = []
        for d in a["dual"]:
            r, t = d["rev5"], d["x20"]
            later = ""
            if r["date"] and t["date"] and r["date"] > t["date"]:
                dd = days_between(t["date"], r["date"])
                mo = int(dd // 30.44)
                gap = f'more than {mo} months' if mo >= 1 else f'{dd} days'
                later = f' (the traditional authorization came {gap} after the 20x one)'
            ag = lambda n: f'{n} {"agency" if n == 1 else "agencies"}'
            bits.append(f'{esc(t["product"])} ({esc(t["csp"])}): {ag(r["n_agencies"])} on its traditional '
                        f'{esc(r["impact"])} authorization, {ag(t["n_agencies"])} on its 20x one{later}')
        n = len(a["dual"])
        dual_txt = (f'<p class="note" style="margin-top:var(--s-3)"><b>Same product, both tracks.</b> '
                    f'{words(n).capitalize()} {"product is" if n == 1 else "products are"} authorized on both. '
                    + "; ".join(bits) + '. Where agencies use these products, they use the traditional authorization.</p>')

    carry = a.get("carried")
    carry_note = (f' The {fmt_date(a["snapshot"])} export is missing business categories for most listings; '
                  f'for {carry["filled"]} listings with no category in it, the category from the latest earlier '
                  f'snapshot ({fmt_date(carry["from"])}) is used.' if carry and carry["filled"] else "")
    carry_li = (f'<li><b>Business categories.</b> The marketplace export for {fmt_date(a["snapshot"])} dropped the '
                f'business categories from most listings at once. Where a listing has no category in that export, '
                f'the category it carried in the latest earlier snapshot ({fmt_date(carry["from"])}) is used '
                f'({carry["filled"]} listings). A listing whose category changed to a different one is not affected.</li>'
                if carry and carry["filled"] else "")
    ic = a.get("impact_carried")
    if ic:
        carry_li += (f'<li><b>Impact levels from {fmt_date(ic["since"])}.</b> The marketplace export from that date '
                     f'lists every product\'s impact level as Unknown. Each listing keeps the impact level it carried in '
                     f'the latest earlier export ({ic["filled"]} listings); listings first seen after that stay Unknown.</li>')
    if a.get("gsa_pmo"):
        carry_li += ('<li><b>GSA on 20x and Program-path listings.</b> The November 3, 2026 export showed the FedRAMP PMO\'s own '
                     'entry under the name of the General Services Administration, the agency FedRAMP sits in, and the export gives '
                     'names, not agency identifiers. So on 20x and Program-path listings GSA is not counted as an agency ATO, unless '
                     'FedRAMP\'s ATO table records one under GSA\'s own agency ID. On traditional Agency-path authorizations GSA counts '
                     'as an agency, as before.</li>')
    if xk.get("atos"):
        carry_li += (f'<li id="kept-20x-atos"><b>20x agency ATOs FedRAMP stopped publishing<sup class="lg">*</sup>.</b> '
                     f'From November 3, 2026 FedRAMP\'s marketplace export stopped showing {xk["atos"]} agency '
                     f'{"ATO" if xk["atos"] == 1 else "ATOs"} on {xk["products"]} 20x {"listing" if xk["products"] == 1 else "listings"}, '
                     f'without notice; its ATO table never carried them. This page counts every agency ATO FedRAMP has '
                     f'recorded for a 20x listing, from its old marketplace feed (April 14 to November 3, 2026), its ATO '
                     f'table and the daily exports, kept in Archstone\'s ATO ledger by agency ID. Counts marked * include '
                     f'ATOs FedRAMP no longer publishes. Today\'s export alone shows an agency ATO on '
                     f'{words(xk["published_with"])} certified 20x {"listing" if xk["published_with"] == 1 else "listings"}.</li>')
    up = a.get("unlisted_pilots") or []
    if up:
        carry_li += ('<li id="unlisted-pilots"><b>20x listings the marketplace no longer shows.</b> FedRAMP\'s old '
                     'marketplace feed, which stopped changing on November 3, 2026, labeled these with a 20x level; '
                     'today\'s export does not list them, and they are not counted on this page: '
                     + "; ".join(f'{esc(r["cso"])} ({esc(r["csp"])}, {esc(r["level"])}'
                                 + (f', PMO authorization {fmt_date(r["pmo_auth_date"])}' if r.get("pmo_auth_date") else "")
                                 + f', in the feed until {fmt_date(r["last"])})' for r in up) + '.</li>')
    lg = a.get("legacy")
    if lg and (lg["impact_level"] or lg["agency_authorizations"]):
        carry_li += (f'<li id="legacy-fields"><b>Traditional fields FedRAMP stopped publishing<sup class="lg">*</sup>.</b> '
                     f'From the November 3, 2026 export on, the marketplace lists every impact level as Unknown '
                     f'(from December 30 on, the field is gone altogether) and leaves the agency ATO list empty on '
                     f'many traditional authorizations, without notice. Where the '
                     f'current export has nothing, traditional listings keep the value from the {fmt_date(lg["date"])} '
                     f'export, the last complete one: the impact level on {lg["impact_level"]} listings and the agency '
                     f'ATOs on {lg["agency_authorizations"]}. '
                     + (f'Another {lg["impact_from_feed"]} keep the impact level FedRAMP\'s old marketplace feed last '
                        f'showed, where it agrees with the listing\'s class. ' if lg.get("impact_from_feed") else "") +
                     f'A traditional ATO count marked * includes ATOs taken from '
                     f'that export. Anything FedRAMP still publishes is shown as published. Source: '
                     f'<code>{esc(lg["file"])}</code>, SHA-256 <code>{esc(lg["sha256"][:12])}</code>, kept with the '
                     f'other daily snapshots.</li>')
    dc = a.get("dates_carried")
    if dc and (dc["filled"] or dc["from_log"]):
        bits = []
        if dc["filled"]:
            bits.append(f'{dc["filled"]} {"listing keeps" if dc["filled"] == 1 else "listings keep"} the last date '
                        f'the marketplace displayed for {"it" if dc["filled"] == 1 else "them"}')
        if dc["from_log"]:
            bits.append(f'{dc["from_log"]} {"listing" if dc["from_log"] == 1 else "listings"} first certified '
                        f'after the date was removed {"is" if dc["from_log"] == 1 else "are"} dated from the first '
                        f'"FedRAMP Certified" entry in {"its" if dc["from_log"] == 1 else "their"} status history')
        carry_li += (f'<li><b>Certification dates from {fmt_date(dc["since"])}.</b> The marketplace stopped showing a '
                     f'certification date for {dc["tracks"]} listings: the export from {fmt_date(dc["since"])} '
                     f'onward leaves the field empty. {"; ".join(bits)}. Listings that never displayed '
                     f'a date stay undated.</li>')

    # Who assessed 20x
    def kept_mark(r):
        return f' <small>(last listed {fmt_date(r["assessor_kept"])})</small>' if r.get("assessor_kept") else ""
    at = a["assessors"]
    def prod_list(ps):
        return "; ".join(esc(r["csp"]) + " — " + card(r) + (' <span class="tag grc">GRC</span>' if r["grc"] else "")
                         + (" (agency ATO)" if r["n_agencies"] else "") for r in ps) or "—"
    asr_rows = "".join(
        f'<tr><td>{esc(d["label"])}</td><td class="n">{len(d["auth"]) + len(d["proc"])}</td><td class="n">{len(d["auth"])}</td>'
        f'<td class="n{" zero" if d["auth"] and d["with"] == 0 else ""}">{d["with"]}</td>'
        f'<td class="n">{d["grc"]}</td><td class="n">{len(d["proc"])}</td>'
        f'<td class="hide-sm small" data-v="{esc("|".join(r["product"] for r in d["auth"]))}">{prod_list(d["auth"])}</td></tr>' for d in at["rows"])
    n_auth_3pao = sum(1 for d in at["rows"] if d["auth"])
    n_proc_only = sum(1 for d in at["rows"] if not d["auth"])
    ua = at["unassessed"]
    asr_notes = []
    if ua:
        asr_notes.append(f'{len(ua)} certified 20x {"product lists" if len(ua) == 1 else "products list"} no recognized '
                         f'assessor: {"; ".join(esc(r["product"]) + (" (" + esc(r["cls"]) + ")" if r["cls"] and r["cls"] != "Unknown" else "") for r in ua)}. '
                         f'Some Class A listings describe their package as a self-attestation.')
    if at["own"]:
        bits = [f'{esc(o["assessor"])} ({esc(o["r"]["product"])}, assessed by {esc(o["r"]["assessor"]) or "no assessor listed"})'
                for o in at["own"]]
        asr_notes.append(f'{words(len(bits)).capitalize()} recognized {"3PAO also holds" if len(bits) == 1 else "3PAOs also hold"} '
                         f'a 20x certification of {"its" if len(bits) == 1 else "their"} own: {"; ".join(bits)}.')
    if at["other"]:
        bits = [f'{esc(k)} ({len(v)})' for k, v in sorted(at["other"].items())]
        asr_notes.append(f'Named as assessor on 20x listings but not in the FedRAMP assessor directory: {", ".join(bits)}.')
    kp = a.get("assessors_kept") or []
    if kp:
        bits = [f'{esc(k["product"])} ({esc(next((r["assessor"] for r in a["tw_cert"] if r["id"] == k["id"]), ""))}, '
                f'last listed {fmt_date(k["last"])})' for k in kp]
        asr_notes.append(f'{words(len(kp)).capitalize()} certified {"listing keeps" if len(kp) == 1 else "listings keep"} '
                         f'an assessor the current export no longer shows: {"; ".join(bits)}.')
    asr_note_html = "".join(f'<p class="note" style="margin-top:var(--s-3)">{t}</p>' for t in asr_notes)
    asr_basis = (f'assessor named on each 20x listing, matched to the FedRAMP assessor directory '
                 f'({ASSESSORS["count"]} recognized assessors, checked {fmt_date(ASSESSORS["checked"])})'
                 if ASSESSORS["count"] else "assessor named on each 20x listing")

    # comparison table
    comp_rows = []
    for c in a["comparisons"]:
        comp_rows.append(f'<tr class="grp"><td colspan="5">{esc(c["label"])}</td></tr>')
        for t in ("Rev5", "20x"):
            s = c["rows"][t]
            zero = ' class="n zero"' if t == "20x" and s["n"] and (s["share"] or 0) < 0.25 else ' class="n"'
            comp_rows.append(
                f'<tr><td>{trk(t)}</td><td class="n">{s["n"]}</td><td{zero}>{s["with"]} ({pct(s["share"])})</td>'
                f'<td class="n">{s["atos"]}</td><td class="n">{dec(s["mean"])}</td></tr>')

    list_rows = []
    ordered = sorted(a["tw_cert"], key=lambda r: (r["n_agencies"] == 0, r["date"] == "", r["date"]))
    for p in ordered:
        tags = []
        if p["grc"]:
            tags.append('<span class="tag grc">GRC</span>')
        list_rows.append(
            f'<tr><td class="n">{p["date"] or "—"}</td><td data-v="{esc(p["product"])}">{card(p)} {" ".join(tags)}</td>'
            f'<td class="hide-sm">{esc(p["csp"])}</td><td class="hide-sm">{esc(p["cert_type"])}</td>'
            f'<td class="hide-sm">{esc(p["cls"])}</td><td class="hide-sm">{esc(p["impact"])}</td>'
            f'<td class="n{" zero" if p["n_agencies"] == 0 else ""}">{p["n_agencies"]}</td>'
            f'<td class="hide-sm" data-v="{esc("|".join(p["agencies"]) or "—")}">{esc("; ".join(p["agencies"])) or "—"}</td>'
            f'<td class="hide-sm">{esc(p["assessor"]) or "—"}{kept_mark(p)}</td></tr>')

    pipe_rows = []
    for p in a["pipeline_rows"]:
        trad = p["track"] == "Rev5"
        pipe_rows.append(
            f'<tr><td class="n">{p["entered"] or "—"}</td><td data-v="{esc(p["product"])}">{card(p)}</td>'
            f'<td class="hide-sm">{esc(p["csp"])}</td><td class="hide-sm">{"Traditional" if trad else "20x"}</td>'
            f'<td class="hide-sm">{esc(p["status"])}</td><td class="hide-sm">{esc(p["assessor"]) or "—"}</td>'
            f'<td class="ck" data-v="{"Yes" if p["ai_tag"] else "No"}">{"✓" if p["ai_tag"] else "–"}</td>'
            f'<td class="hide-sm" data-v="{esc("|".join(p["notes"]) or "—")}">{esc("; ".join(p["notes"])) or "—"}</td></tr>')
    n_pipe, n_amb_rows = len(a["pipeline_rows"]), len(a["ambiguous"])
    # Queue AI share: the providers' own "Artificial Intelligence (AI)" category. Shown only when most of
    # the queue has categories, the same rule that holds back the carousel card.
    ai_ok = a["pipeline"]["n"] and a["pipeline_tagged"] / a["pipeline"]["n"] >= .8
    ai_big = (f'<div><span class="num">{a["pipeline_ai"]}</span><span class="lbl">tagged AI by their providers</span></div>'
              if ai_ok else "")
    ai_note = ('<p class="note"><b>AI</b> here is the "Artificial Intelligence (AI)" business category providers choose for '
               'their own listing; nobody verifies it. Some AI products do not carry it, so the count may be low. '
               'Filter the AI column in <a href="#pipeline-list">every listing in the 20x queue</a> to see them.</p>'
               if ai_ok else "")

    def class_row(name, sub, st, total=False):
        share = st["share"] or 0
        z = " zero" if st["with"] == 0 else ""
        return (f'<div class="cls-row{" total" if total else ""}"><div class="cls-name">{esc(name)}<small>{esc(sub)}</small></div>'
                f'<div class="track" role="img" aria-label="{st["with"]} of {st["n"]} with an agency ATO">'
                f'<div class="fill" style="width:{share * 100:.1f}%"></div></div>'
                f'<div class="cls-val"><span class="pc{z}">{share:.0%}</span>'
                f'<span class="of">{st["with"]} of {st["n"]} {"product" if st["n"] == 1 else "products"}</span></div></div>')

    def impact_txt(imp):
        known = {k: v for k, v in imp.items() if k and k != "Unknown"}
        if not known:
            return "impact level not listed"
        if len(known) == 1 and sum(known.values()) == sum(imp.values()):
            return f"all {next(iter(known))}"
        return ", ".join(f"{v} {k}" for k, v in sorted(known.items(), key=lambda x: -x[1])) + (
            f", {imp.get('Unknown', 0)} not listed" if imp.get("Unknown") else "")

    class_rows = "".join(class_row(c["cls"], impact_txt(c["impacts"]), c) for c in a["by_class"])
    pil = [r for r in a["tw_cert"] if r["cert_program"] == "20x Pilot"]
    opn = [r for r in a["tw_cert"] if r["cert_program"] != "20x Pilot"]
    class_rows += class_row("20x Pilot", "invitation-only, all classes", stats(pil), total=True)
    class_rows += class_row("Open 20x", "all classes", stats(opn))
    class_rows += class_row("All 20x", f'{a["tw_stats"]["n"]} certified', a["tw_stats"], total=True)
    ng = a["nongrc_stats"]
    class_rows += class_row("20x excluding GRC vendors", f'{ng["n"]} certified, GRC classification feed removed', ng)

    adopter_rows = "".join(
        f'<tr><td>{esc(d["agency"])}</td><td>{esc(", ".join(r["product"] for r in d["x20"]))}</td>'
        f'<td class="n">{len(d["x20"])}</td><td class="n">{d["rev5"]}{legacy_mark(d["rev5_legacy"], a)}</td></tr>'
        for d in a["agency_adopters"])
    top_rows = "".join(
        f'<tr><td>{esc(d["agency"])}</td><td class="n">{d["rev5"]}{legacy_mark(d["rev5_legacy"], a)}</td>'
        f'<td class="n{" zero" if d["x20"] == 0 else ""}">{d["x20"]}</td></tr>' for d in a["top_rev5"])
    gsa_txt = ""
    if a["gsa_rev5"] is not None:
        gsa_txt = (f' The General Services Administration, which runs FedRAMP, relies on {a["gsa_rev5"]} '
                   f'traditionally authorized products and {a["gsa_x20"]} 20x {"product" if a["gsa_x20"] == 1 else "products"}.')

    grc_rows = ""
    for i, g in enumerate(a["grc_share"]):
        sh = g["share"] or 0
        sep = " sep" if g["label"] != a["grc_share"][i - 1]["label"] and i else ""
        grc_rows += (f'<div class="cls-row{sep}"><div class="cls-name">{esc(g["label"])}<small>{esc(g["sub"])}</small></div>'
                     f'<div class="track grc" role="img" aria-label="{g["k"]} of {g["n"]} are GRC tools">'
                     f'<div class="fill grc" style="width:{sh * 100:.1f}%"></div></div>'
                     f'<div class="cls-val"><span class="pc">{sh:.0%}</span>'
                     f'<span class="of">{g["k"]} of {g["n"]} {"product" if g["n"] == 1 else "products"}</span></div></div>')
    grc_prod_rows = "".join(
        f'<tr><td data-v="{esc(r["product"])}">{card(r)}</td><td class="hide-sm">{esc(r["csp"])}</td><td class="n">{r["date"] or "—"}</td>'
        f'<td class="ck">{"✓" if r["grc_tag"] else "–"}</td><td class="ck">{"✓" if r["grc"] else "–"}</td>'
        f'<td class="n{" zero" if r["n_agencies"] == 0 else ""}">{r["n_agencies"]}</td></tr>' for r in a["grc_products"])

    def track_col(title, ps):
        n_atos = sum(r["n_agencies"] for r in ps)
        n_ag = len({ag for r in ps for ag in r["agencies"]})
        z = lambda v: ' class="zero"' if v == 0 else ""
        rows_html = ""
        for r in ps:
            units = "".join(f'<span class="u" title="{esc(ag)}"></span>' for ag in r["agencies"]) or '<span class="u none">No agency</span>'
            rows_html += (f'<div class="prow"><div class="pn">{card(r)}<small>{esc(r["csp"])} · '
                          f'{esc(r["impact"]) if r["impact"] != "Unknown" else "impact not listed"} · '
                          f'{fmt_date(r["date"]) if r["date"] else "no date"}</small></div>'
                          f'<div class="pc{" zero" if r["n_agencies"] == 0 else ""}">{r["n_agencies"]}</div>'
                          f'<div class="units" aria-label="{esc("; ".join(r["agencies"]) or "No agency ATO")}">{units}</div></div>')
        return (f'<div class="trk"><h3>{title}</h3><p class="tot"><span><b>{len(ps)}</b> GRC products</span>'
                f'<span><b{z(n_atos)}>{n_atos}</b> agency ATOs</span><span><b{z(n_ag)}>{n_ag}</b> distinct agencies</span></p>'
                f'{rows_html or "<p>No GRC products on this track.</p>"}</div>')

    def grc_by_type():
        order = [("Rev5", "Agency", "Traditional, agency path", "sponsored by an agency from the start"),
                 ("Rev5", "JAB", "Traditional, JAB path", "Joint Authorization Board"),
                 ("Rev5", "Program", "Traditional, program path", "certified by the FedRAMP PMO"),
                 ("20x Pilot", "Program", "20x Pilot", "certified by the FedRAMP PMO"),
                 ("20x", "Program", "20x", "certified by the FedRAMP PMO")]
        ps_all = a["grc_by_track"]["Rev5"] + a["grc_by_track"]["20x"]
        rows_ = []
        for ctype, path, name, sub in order:
            ps = [r for r in ps_all if r["cert_program"] == ctype and r["path"] == path]
            if ps:
                rows_.append((name, sub, ps, False))
        x20 = a["grc_by_track"]["20x"]
        if len({r["cert_program"] for r in x20}) > 1:
            rows_.append(("All 20x", "Pilot and current combined", x20, True))
        top = max(len(r[2]) for r in rows_)
        out = ""
        for name, sub, ps, total in rows_:
            ps = sorted(ps, key=lambda r: -r["n_agencies"])
            w = f"{len(ps) / top * 100:.2f}%"
            segs = "".join(
                f'<span class="seg {"has" if r["n_agencies"] else "none"}" '
                f'title="{esc(r["product"])}: {r["n_agencies"]} agency {"ATO" if r["n_agencies"] == 1 else "ATOs"}"></span>'
                for r in ps)
            st = stats(ps)
            if st["with"] == st["n"]:
                txt = f'all {st["n"]} with an agency ATO'
            elif st["with"] == 0:
                txt = f'none with an agency ATO'
            else:
                txt = f'{st["with"]} with an agency ATO'
            out += (f'<div class="sb-row{" total" if total else ""}"><div class="cls-name">{esc(name)}<small>{esc(sub)}</small></div>'
                    f'<div class="sb-track"><div class="sb" style="width:{w}" role="img" '
                    f'aria-label="{st["n"]} GRC products, {st["with"]} with an agency ATO">{segs}</div></div>'
                    f'<div class="sb-val"><b>{st["n"]}</b> <span class="{"zero" if st["with"] == 0 else ""}">{txt}</span>'
                    f'<small>{st["atos"]} agency {"ATO" if st["atos"] == 1 else "ATOs"}</small></div></div>')
        return out

    grc_track_html = (track_col("Traditional FedRAMP", a["grc_by_track"]["Rev5"])
                      + track_col("FedRAMP 20x", a["grc_by_track"]["20x"]))

    fmt_days = lambda v: "—" if v is None else f"{round(v):,}"
    tm_x20, tm_r5, tm_pel = (fmt_days(a["timing"]["x20_median"]), fmt_days(a["timing"]["rev5_median"]),
                             fmt_days(a["timing"]["pilot_elapsed_median"]))
    coh = a["timing"]["cohort"]
    longest_txt = (f'. None has been certified after day {coh["longest"]}' if coh["longest"] is not None
                   and coh["waiting"] and coh["longest"] < coh["window"] else "")

    n_amb = len(a["ambiguous"])
    amb_txt = (f' <b>The count may be low.</b> Another {n_amb} {"listing is" if n_amb == 1 else "listings are"} in the same Initial Implementation intake status but carry the marketplace\'s traditional-track label, with no sponsoring agency. One of them describes its own trust center as a FedRAMP 20x trust center, and the same provider also has a separate 20x listing, so the marketplace\'s track label for listings in intake is not reliable.'
               if n_amb else "")

    removed_html = ""
    if a.get("removed"):
        allrm = a["removed"]
        rm = [r for r in allrm if r["kind"] == "removed"]
        other = [r for r in allrm if r["kind"] != "removed"]
        rm20 = [r for r in rm if r["track"] == "20x"]
        rmc = [r for r in rm if r["certified"]]
        since_txt = f' since {fmt_date(a["tracking_since"])}' if a.get("tracking_since") else ""

        def hist_html(r):
            h = r["history"]
            sid = h["successor_id"]
            def link(i):
                return f'<a href="{MARKETPLACE_URL}{esc(i)}/" rel="noopener"><code>{esc(i)}</code></a>'
            def st(v):
                return esc(v) if v else '<span class="abs">not in export</span>'
            runs = "".join(
                f'<tr><td class="n">{x["from"]}{"" if x["to"] == x["from"] else " – " + x["to"]}</td><td>{st(x["state"][0])}</td>'
                + (f'<td>{st(x["state"][1])}</td>' if sid else "") + '</tr>' for x in h["runs"])
            evs = "".join(
                f'<li><span class="d">{e["date"]}</span> <code>{esc(e["id"])}</code> {esc(e["text"])}</li>' for e in h["events"]) \
                or "<li>No status changes recorded on the listing.</li>"
            succ_txt = (f' Successor {link(sid)}: {esc(h["succ_status"])}'
                        f'{", " + esc(h["succ_impact"]) if h["succ_impact"] and h["succ_impact"] != "Unknown" else ""}'
                        f', {h["succ_agencies"]} {"agency" if h["succ_agencies"] == 1 else "agencies"} in the current export.' if sid else "")
            c = r.get("check")
            if c and c.get("page") == "live":
                chk = (f' <b>Product page checked {c["checked"]}: live</b>, showing {esc(c.get("page_status") or "no status")}'
                       f'{", as of " + c["page_as_of"] if c.get("page_as_of") else ""}'
                       f'{", " + esc(c["page_impact"]) if c.get("page_impact") else ""}.')
            elif c and c.get("page") == "missing":
                chk = f' Product page checked {c["checked"]}: not found.'
            else:
                chk = ""
            return (f'<div class="hist-body"><p>Listing {link(h["id"])}{"" if c and c.get("page") == "live" else " (that page may no longer resolve)"}.{chk} '
                    f'Status date on the record: {h["status_date"] or "none"}.{succ_txt}</p>'
                    f'<div class="hist-grid"><div><h4>In Archstone\'s dated snapshots of the export</h4>'
                    f'<table class="hist-t"><thead><tr><th class="n">Snapshots</th><th>{esc(h["id"])}</th>'
                    + (f'<th>{esc(sid)}</th>' if sid else "") + f'</tr></thead><tbody>{runs}</tbody></table></div>'
                    f'<div><h4>Status changes recorded on the listing{"s" if sid else ""}</h4><ul class="ev">{evs}</ul></div></div>'
                    f'<p class="src">Source: FedRAMP Marketplace export, event log fields and Archstone snapshots from {fmt_date(a["tracking_since"])}. '
                    f'The export does not explain why a listing appears or is withdrawn.</p></div>')

        def rm_row(r, extra=""):
            hid = "h-" + re.sub(r"[^A-Za-z0-9]", "", r["history"]["id"])
            span = 7 if extra else 6
            return (f'<tr><td>{esc(r["product"])}<br><span class="hide-sm" style="color:var(--ink-soft)">{esc(r["csp"])}</span>'
                    f'<br><button type="button" class="hist-btn" aria-expanded="false" aria-controls="{hid}">History</button></td>'
                    f'<td>{esc(trk(r["cert_type"]))}</td><td>{esc(r["status"])}</td><td class="n">{r["date"] or "—"}</td>'
                    f'<td class="n{" zero" if r["n_agencies"] == 0 else ""}">{r["n_agencies"]}</td>{extra}<td class="n">{r["last_seen"]}</td></tr>'
                    f'<tr class="hist" id="{hid}" hidden><td colspan="{span}">{hist_html(r)}</td></tr>')

        rows_rm = "".join(rm_row(r) for r in rm)
        main_tbl = (f"""<div class="tbl"><table>
        <thead><tr><th>Product</th><th>Track</th><th>Status when last seen</th><th class="n">Certified</th><th class="n">Agencies</th><th class="n">Last seen</th></tr></thead>
        <tbody>{rows_rm}</tbody>
      </table></div>""" if rm else "")
        main_tbl = fold(f'Show the {len(rm)} removed {"listing" if len(rm) == 1 else "listings"}', main_tbl) if rm else ""

        def why(r):
            if r["kind"] == "superseded":
                return f'Superseded: certified as {esc(r["successor"])}'
            if r["kind"] == "relisted":
                return f'Relisted: on the marketplace as {esc(r["successor_id"])} ({esc(r.get("successor_status") or "status not shown")})'
            if r["kind"] == "on_page":
                c = r["check"]
                st = esc(c.get("page_status") or "status not shown")
                asof = f', as of {c["page_as_of"]}' if c.get("page_as_of") else ""
                return f'Missing from the export; product page live ({st}{asof}), checked {c["checked"]}'
            return f'Brief appearance: in the export {r["first_seen"]} to {r["last_seen"]} only'

        other_html = ""
        if other:
            n_sup = sum(1 for r in other if r["kind"] == "superseded")
            n_pg = sum(1 for r in other if r["kind"] == "on_page")
            n_rl = sum(1 for r in other if r["kind"] == "relisted")
            n_tr = len(other) - n_sup - n_pg - n_rl
            parts = []
            if n_sup:
                parts.append(f'<b>Superseded ({n_sup}):</b> the provider holds a FedRAMP Certified listing under the same marketplace ID with a suffix added, which is how the marketplace records an uplift or re-certification; the older listing was never updated.')
            if n_rl:
                parts.append(f'<b>Relisted ({n_rl}):</b> the same provider and product are on the current export under a different marketplace ID. Most were re-issued on November 3, 2026, when FedRAMP moved the marketplace to a new backend.')
            if n_pg:
                parts.append(f'<b>Product page live ({n_pg}):</b> the listing is missing from the marketplace export, but its own product page on the marketplace is still up and shows the status given in the row. The export and the site disagree; these are not treated as removals.')
            if n_tr:
                parts.append(f'<b>Brief appearance ({n_tr}):</b> the listing was not in the export when tracking began and was gone again within {TRANSIENT_DAYS} days. Most are "In Process" records whose last recorded update is years old.')
            rows_o = "".join(rm_row(r, f'<td>{why(r)}</td>') for r in sorted(other, key=lambda r: (r["kind"], r["product"].lower())))
            other_html = fold(f"Not counted as removals ({len(other)})", f"""<p class="note">These listings are missing from the current export but are not counted as removals. {" ".join(parts)} The export does not say why a listing appears or is withdrawn, and this page does not infer either; open a row's history for the evidence.</p>
      <div class="tbl"><table>
        <thead><tr><th>Product</th><th>Track</th><th>Status when last seen</th><th class="n">Certified</th><th class="n">Agencies</th><th>Why not counted</th><th class="n">Last seen</th></tr></thead>
        <tbody>{rows_o}</tbody>
      </table></div>""")

        removed_html = f"""<section class="fig wide" id="removed">
      <h2>Removed from the marketplace</h2>
      <div class="big">
        <div><span class="num">{len(rm)}</span><span class="lbl">{"listing" if len(rm) == 1 else "listings"} removed{since_txt}, both tracks</span></div>
        <div><span class="num{" gap" if rm20 else ""}">{len(rm20)}</span><span class="lbl">of them on the 20x track</span></div>
        <div><span class="num">{len(rmc)}</span><span class="lbl">of them had been certified</span></div>
      </div>
      <p class="note">Listings that appeared in an earlier snapshot of the marketplace export and are missing from the current one, with their status as last seen. A listing is not counted if a newer listing for the same product (same ID plus a suffix) is certified, if the same provider and product are still listed under a different ID, or if it was absent from the first snapshot and in the export for under {TRANSIENT_DAYS} days; those are listed separately below. Snapshots have been kept{since_txt}, so removals before then are not visible. The export does not say why a listing was removed.</p>
      {main_tbl}
      {other_html}
      {prov(a, digest, "comparison of dated marketplace snapshots")}
    </section>
"""

    rev5_since = a["rev5_since"]
    grc_list = ", ".join(esc(x) for x in a["grc_providers"])
    title = "FedRAMP 20x agency adoption"
    desc = (f'{tw["n"]} FedRAMP 20x certifications, {tw["with"]} with an agency ATO. '
            f'Updated from the FedRAMP Marketplace on {fmt_date(a["snapshot"])}.')

    return f"""<!DOCTYPE html>
<!-- generated by scripts/fedramp/build_page.py from products-{a["snapshot"]} ({digest[:12]}) at {built}. Do not edit by hand. -->
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{title} | Archstone Security</title>
<meta name="description" content="{esc(desc)}">
<link rel="canonical" href="{SITE}{PAGE_PATH}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Archstone Security">
<meta property="og:title" content="{esc(h1)}">
<meta property="og:description" content="{esc(desc)}">
<meta property="og:url" content="{SITE}{PAGE_PATH}">
<meta property="og:image" content="{SITE}{PAGE_PATH}og.png?v={a["snapshot"]}">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="{tw["n"]} FedRAMP 20x certifications, {tw["with"]} with an agency ATO. FedRAMP Marketplace data, {fmt_date(a["snapshot"])}.">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="{SITE}{PAGE_PATH}og.png?v={a["snapshot"]}">
<meta name="data-snapshot" content="{a["snapshot"]}">
<meta name="data-sha256" content="{digest}">
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" sizes="96x96" href="/favicon/favicon-96x96.png">
<link rel="apple-touch-icon" href="/favicon/apple-touch-icon.png">
<link rel="preload" href="/font/IBMPlexSans-Regular.woff2" as="font" type="font/woff2" crossorigin>
<link rel="preload" href="/font/IBMPlexSans-SemiBold.woff2" as="font" type="font/woff2" crossorigin>
<link rel="preload" href="/font/IBMPlexMono-Medium.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="/css/tokens.css">
<style>{CSS}</style>
</head>
<body>
{nav_html}
<main class="wrap">
  <p class="eyebrow">Archstone Security · Research · FedRAMP</p>
  <h1>{esc(h1)}</h1>
  <p class="lede">{lede}</p>
  {intro_html}
  <div class="meta">
    <span><b>Data</b> FedRAMP Marketplace, {fmt_date(a["snapshot"])}</span>
    <span><b>Records</b> {a["records"]:,}</span>
    <span data-checked="{esc(a["checked"])}"><b>Last checked</b> {fmt_date(a["checked"])}</span>
    <span><a href="20x-products.csv">Certified 20x products (CSV)</a></span> <span><a href="20x-pipeline.csv">20x queue (CSV)</a></span>
  </div>

  <form class="lkup" action="/fedramp-lookup/" method="get" role="search">
    <label for="lkup-q"><span class="lkup-q">What can a listing actually be used for?</span><span class="lkup-sub">Look up any of the {a["records"]:,} marketplace listings.</span></label>
    <div><input id="lkup-q" name="q" type="search" placeholder="Provider, product or FR ID" autocomplete="off"><button type="submit">Look up</button></div>
  </form>

  <div class="figs">
    <section class="fig wide" id="timeline">
      <h2>{esc(tl_title).replace("changes where in", "changes <em>where</em> in", 1)}</h2>
      <p class="note">Every row starts on the day the product's marketplace listing entered the process. The grey bar runs to its 20x certification; the dashed line runs from there to today. The shaded band is where a traditional FedRAMP authorization usually lands, middle half of products, measured the same way from the listing date. A traditional agency-path authorization comes with its sponsoring agency, so it is the point where an agency is relying on the product. For 20x that point has not arrived.</p>
      <div class="stats3">
        <div><span class="num">{coh["k"]} of {coh["n"]}</span><span class="lbl">2026-program 20x listings in the process at least {coh["window"]} days that were certified within {coh["window"]}; {coh["waiting"]} are still waiting{longest_txt}. Pilot listings excluded: the pilot ran to a fixed window.</span></div>
        <div><span class="num">{tm_r5}<small>days</small></span><span class="lbl">median to a traditional authorization, which arrives with its sponsoring agency</span></div>
        <div><span class="num gap">{tm_pel}<small>days</small></span><span class="lbl">median time since entering for the {a["timing"]["pilot_wait_n"]} pilot products still without an agency; {a["timing"]["pilot_past_rev5"]} are past the traditional median</span></div>
      </div>
      <div class="legend"><span>{legend_swatch("tl-proc")}In process</span><span>{legend_swatch("tl-pil")}In process, pilot</span><span>{legend_swatch("tl-auth")}Certified</span><span>{legend_swatch("tl-tail")}Since certification, no agency ATO</span><span>{legend_swatch("tl-has")}Has an agency ATO</span><span>{legend_swatch("tl-recert")}Listing re-certified</span><span>{legend_swatch("tl-band")}Traditional, middle half of products</span></div>
      <div class="scroll">{timeline_chart(a)}</div>
      <p class="note" style="margin-top:var(--s-3)">{len(a["tw_cert"]) - len(a["tl_rows"])} certified 20x {"product is" if len(a["tw_cert"]) - len(a["tl_rows"]) == 1 else "products are"} left out because {"its" if len(a["tw_cert"]) - len(a["tl_rows"]) == 1 else "their"} status history starts at certification. Agency ATO dates are not in the export, so a filled tail means an agency relies on the product now, not since the date it was certified. Pilots are included here because the question is how long agency adoption takes, which the invitation did not shorten. Both tracks are timed from the marketplace listing; preparation before a listing appears is not visible on either.</p>
      {prov(a, digest, f'status history of {len(a["tl_rows"])} 20x and {a["timing"]["rev5_n"]} traditional listings certified since {fmt_date(a["first"])}; days counted from each listing\'s first event on the 20x track (Agency Authorization In Process for traditional listings)')}
    </section>

    {time_by_class(a, digest)}
    <section class="fig wide" id="by-class">
      <h2>Agency adoption of 20x, by class and program</h2>
      <p class="note">Share of certified 20x products in each class with at least one agency ATO besides the FedRAMP PMO. The filled part of each bar is agency adoption; the rest is certifications no agency has relied on.</p>
      <div class="cls">{class_rows}</div>
      {prov(a, digest, f'{len(a["tw_cert"])} 20x products with FedRAMP Certified status, by marketplace class')}
    </section>

    <section class="fig wide" id="agencies">
      <h2>Which agencies have relied on 20x</h2>
      <div class="big">
        <div><span class="num gap">{len(a["agency_adopters"])}</span><span class="lbl">agencies with any 20x ATO</span></div>
        <div><span class="num">{a["n_agencies_total"]}</span><span class="lbl">agencies with any FedRAMP ATO on the marketplace</span></div>
      </div>
      <p class="note">Agencies as the marketplace names them, so departments and their components count separately. FedRAMP PMO excluded.{gsa_txt}</p>
      <div class="tbl"><table>
        <thead><tr><th>Agency</th><th>20x products it relies on</th><th class="n">20x ATOs</th><th class="n">Traditional ATOs</th></tr></thead>
        <tbody>{adopter_rows or '<tr><td colspan="4">No agency other than the FedRAMP PMO is listed on any 20x product.</td></tr>'}</tbody>
      </table></div>
      {fold("The ten heaviest users of traditional FedRAMP", f'''<div class="tbl"><table>
        <thead><tr><th>Agency</th><th class="n">Traditional ATOs</th><th class="n">20x ATOs</th></tr></thead>
        <tbody>{top_rows}</tbody>
      </table></div>''')}
      {prov(a, digest, "Agencies listed on FedRAMP Certified products; each agency counted once per product")}
    </section>

    {sam_section(a.get("sam"))}
    <section class="fig wide" id="grc-share">
      <h2>How much of 20x is GRC tooling</h2>
      <p class="note">Share of products that are governance, risk and compliance tools, counted two ways. The <b>self-declared tag</b> is the "Governance, Risk, and Compliance (GRC)" business category providers choose for their own marketplace listing; it applies to both tracks the same way. The <b>classification feed</b> is a separately maintained list of providers whose product is compliance automation (feed data as of {fmt_date(a["grc_date"])}); it catches vendors that did not tag themselves, and is applied here to certified 20x products only.{carry_note}</p>
      <div class="cls">{grc_rows}</div>
      {fold("Certified 20x products counted as GRC, by either method", f'''<div class="list tbl" data-filter><table>
        <thead><tr><th>Product</th><th class="hide-sm">Provider</th><th class="n" data-sort data-sort-on="1">Certified</th><th class="ck">Self-tagged</th><th class="ck">Classified</th><th class="n">Agencies</th></tr></thead>
        <tbody>{grc_prod_rows}</tbody>
      </table></div>''')}
      {prov(a, digest, f'business categories each provider chose for its listing; GRC classification feed, {fmt_date(a["grc_date"])}')}
    </section>

    <section class="fig wide" id="grc-adoption">
      <h2>Which ATOs do agencies prefer for GRC tools?</h2>
      <p class="note">GRC products are those from providers in the GRC classification feed (data as of {fmt_date(a["grc_date"])}), applied identically to both tracks. Agency ATOs exclude the FedRAMP PMO.</p>
      <h3 class="sub">GRC tool adoption by track</h3>
      <p class="note">One block per certified GRC product, on a common scale. Filled blocks have at least one agency ATO; open blocks have none. A traditional agency-path authorization has a sponsoring agency by definition, so that row is filled by construction. Hover a block for the product.</p>
      <div class="legend"><span>{legend_swatch("sb-has")}With an agency ATO</span><span>{legend_swatch("sb-none")}No agency ATO</span></div>
      <div class="sbs gbwrap">{grc_by_type()}</div>
      {fold("Every GRC product, one square per agency ATO", f'''<p class="note">Hover a square for the agency.</p>
      <div class="tracks">{grc_track_html}</div>''')}
      {prov(a, digest, f'FedRAMP Certified products from providers in the GRC classification feed, {fmt_date(a["grc_date"])}')}
    </section>

    <section class="fig wide" id="pipeline">
      <p class="eyebrow">In the 20x pipeline now</p>
      <div class="big">
        <div><span class="num">{a["pipeline"]["n"]}</span><span class="lbl">20x products in process</span></div>
        <div><span class="num gap">{a["pipeline"]["with"]}</span><span class="lbl">with an agency named</span></div>
        {ai_big}
      </div>
      <p class="note">Products in Initial Implementation or In Process on the 20x track. A traditional agency-path authorization needs a sponsoring agency before it starts; a 20x one does not, and so far none in the queue has one.{amb_txt}</p>
      {ai_note}
      {prov(a, digest, "20x products not yet certified, excluding Legacy FedRAMP Ready")}
    </section>

    <section class="fig wide" id="assessors">
      <h2>Who assessed 20x</h2>
      <div class="big">
        <div><span class="num">{n_auth_3pao}</span><span class="lbl">recognized 3PAOs have assessed a certified 20x product</span></div>
        <div><span class="num">{n_proc_only}</span><span class="lbl">more are named only on 20x listings still in process</span></div>
        <div><span class="num">{len(ua)}</span><span class="lbl">certified 20x products list no recognized assessor</span></div>
      </div>
      <p class="note">The assessor each provider names on its marketplace listing, matched to FedRAMP's directory of recognized assessors. A count is the number of listings that name the firm, not a measure of quality. For listings still in process the name is the provider's own statement and can change before certification, and work a provider has not yet put on the marketplace is not counted. FedRAMP's export sometimes drops the assessor from a certified listing and later restores it. A certified listing therefore keeps the last recognized 3PAO it named until the export names a different one; a blank entry, the FedRAMP PMO or placeholder text does not replace it. Hover a bar for the products. "With agency ATO" excludes the FedRAMP PMO.</p>
      <div class="legend"><span>{legend_swatch("asr-c")}Certified 20x products</span><span>{legend_swatch("asr-p")}20x listings in process</span><span>{legend_swatch("asr-none")}Certified, no recognized assessor</span></div>
      <div class="scroll">{assessor_chart(at)}</div>
      {fold("Every assessor and the products it assessed", f'''<div class="list tbl" data-filter><table>
        <thead><tr><th>3PAO</th><th class="n" data-sort data-sort-type="num" data-sort-on="-1">Total 20x</th><th class="n" data-sort data-sort-type="num">20x certified</th><th class="n">With agency ATO</th><th class="n" data-sort data-sort-type="num">GRC-vendor clients</th><th class="n" data-sort data-sort-type="num">In process</th><th class="hide-sm">Certified products</th></tr></thead>
        <tbody>{asr_rows or '<tr><td colspan="7">No 20x listing names a recognized assessor.</td></tr>'}</tbody>
      </table></div>''')}
      {asr_note_html}
      {prov(a, digest, asr_basis)}
    </section>

    <section class="fig wide" id="monthly">
      <h2>20x certifications per month</h2>
      <p class="note">By marketplace certification date, from the first 20x certification to {fmt_date(a["snapshot"])}. GRC vendors are a large share of what the program has certified; agency reliance barely registers.</p>
      <div class="legend"><span>{legend_swatch("seg-grc")}GRC / compliance vendors, no agency</span><span>{legend_swatch("seg-other")}Other providers, no agency</span><span>{legend_swatch("seg-agency")}With an agency ATO</span></div>
      <div class="scroll">{bar_chart(a)}</div>
      {prov(a, digest, f'{dated} dated 20x certifications, {dated_with} with an agency ATO')}
    </section>

    {removed_html}
    <section class="fig wide" id="list">
      <h2>All certified 20x products</h2>
      <p class="note">Products with an agency ATO first, then by certification date.</p>
      {fold(f'Show all {len(list_rows)} products', f'''<div class="list tbl" data-filter><table>
        <thead><tr><th class="n" data-sort="Agency ATO first">Certified</th><th>Product</th><th class="hide-sm">Provider</th><th class="hide-sm">Track</th><th class="hide-sm">Class</th><th class="hide-sm">Impact</th><th class="n">Agencies</th><th class="hide-sm">Which</th><th class="hide-sm">Assessor</th></tr></thead>
        <tbody>{"".join(list_rows)}</tbody>
      </table></div>''')}
      {prov(a, digest, "20x and 20x Pilot products with FedRAMP Certified status")}
    </section>

    <section class="fig wide" id="pipeline-list">
      <h2>Every listing in the 20x queue</h2>
      <p class="note">The {a["pipeline"]["n"]} listings on the 20x track that are in intake or review{f", plus the {n_amb_rows} intake listings the marketplace labels traditional with no sponsoring agency" if n_amb_rows else ""}. Newest first by the date each entered the process. Class and impact level are not set on any listing until certification, so they are left out. The AI column is the provider's own business category{"; the traditional-labeled listings are not in the AI count above" if n_amb_rows else ""}.</p>
      {fold(f'Show all {len(pipe_rows)} listings', f'''<div class="list tbl" data-filter><table>
        <thead><tr><th class="n" data-sort data-sort-on="-1">Entered</th><th>Product</th><th class="hide-sm">Provider</th><th class="hide-sm">Marketplace label</th><th class="hide-sm">Status</th><th class="hide-sm">Assessor</th><th class="ck">AI (self-tagged)</th><th class="hide-sm">Notes</th></tr></thead>
        <tbody>{"".join(pipe_rows)}</tbody>
      </table></div>''')}
      {prov(a, digest, f"{n_pipe} listings: 20x not yet certified, excluding Legacy FedRAMP Ready, plus traditional-labeled Initial Implementation listings with no agency")}
    </section>
  </div>

  <section class="read" id="method">
    <h2>How these numbers are made</h2>
    <ul>
      <li><b>Source.</b> The FedRAMP Marketplace's own JSON export, downloaded on a schedule and kept as dated snapshots. The page is rebuilt whenever the export changes.</li>
      <li><b>Agency ATO</b> means an agency other than the FedRAMP PMO listed on the product. The PMO records an agency use on every 20x certification, so the marketplace's own ATO count shows at least one for every 20x product. That entry is removed everywhere on this page.</li>
      <li><b>Certification date</b> is the marketplace's certification date for the product. The export lists the agencies on each product but not the date each agency signed, so this measures reliance as it stands today, not when it happened.</li>
      {carry_li}
      <li><b>Traditional FedRAMP</b> is the agency and JAB authorization track. The marketplace export, and the CSV download on this page, label it "Rev5".</li>
      <li><b>Assessors</b> are the 3PAO each provider names on its listing, matched to FedRAMP's directory of recognized assessors (a copy is kept in this site's repository and compared with FedRAMP's published directory daily; last confirmed identical {fmt_date(ASSESSORS["checked"]) if ASSESSORS["checked"] else "periodically"}), with the spelling variants providers use mapped to one name. For listings still in process the named assessor is the provider's own statement.</li>
      <li><b>GRC and compliance vendors</b> are identified from a separately maintained provider classification feed (data as of {fmt_date(a["grc_date"])}), matched by provider name, and shown alongside the GRC business category providers choose for their own marketplace listings.</li>
      <li><b>AI platforms</b> are identified from a short provider list maintained alongside the GRC feed and applied to 20x products only. The marketplace's own "Artificial Intelligence (AI)" category is not used for certified products: several AI products, including ChatGPT and Gemini, are not tagged with it. The list cannot cover the queue, which changes daily, so the queue's AI count uses the self-declared category and is marked as such; read it as a floor.</li>
      <li><b>Reclassification.</b> No 20x record in the current export carries status history from before 2025 or an agency ATO inherited from a traditional authorization. A product certified on both tracks counts separately on each; its agencies on the traditional listing count toward traditional FedRAMP. A listing that is only FedRAMP Ready on one track is not counted as a match, since Ready is not an authorization. Snapshots are kept so that a record converted in place will show up when two exports are compared.</li>
      <li><b>Track labels for new listings.</b> Listings in the Initial Implementation intake status carry a traditional or 20x track label that does not always match the program the provider is pursuing, and at least one provider is listed twice, once on each track. Certified products and agency ATOs are not affected; counts of products still in process should be read as approximate.</li>
      <li><b>Limits.</b> Withdrawn and expired products are not in the export. Class A 20x entries without a certification date are included in totals and left out of anything plotted by date.</li>
    </ul>
  </section>

  <footer>
    <span>Archstone Security</span>
    <span>Data as of {fmt_date(a["snapshot"])}</span>
    <span><a href="{MARKETPLACE_URL}">FedRAMP Marketplace</a></span>
    <span><a href="/research.html">More research</a></span>
    <span><a href="mailto:contact@archstonesecurity.com?subject=20x%20adoption%20%E2%80%94%20correction">Corrections welcome</a></span>
  </footer>
</main>
{NAV_JS}
{FILTER_JS}
{FOLD_JS}
<!-- Cloudflare Web Analytics --><script type='module' src='https://static.cloudflareinsights.com/beacon.min.js' data-cf-beacon='{{"token": "bbb997af2e1e46c4bfc0f95ebff155db"}}'></script><!-- End Cloudflare Web Analytics -->
</body>
</html>
"""


def carry_categories(raw_dir: Path, current: Path, products: list[dict]) -> dict | None:
    """If this export has lost most of its business categories, fill each empty listing from the
    latest earlier snapshot that had categories for it. Returns what was done, or None.

    The marketplace export has dropped categories wholesale (Oct 20, 2026: 592 listings with a
    category on Oct 16, 237 four days later, with no listing moving to a different category).
    Only empty lists are filled, and only when coverage collapses, so a provider that genuinely
    changes its category still shows the change."""
    cover = lambda ps: sum(1 for p in ps if p.get("business_categories")) / max(len(ps), 1)
    cur_date = snapshot_date(current)
    earlier = [f for f in sorted(raw_dir.glob("products-*.json.gz")) if snapshot_date(f) < cur_date]
    if not earlier:
        return None
    prev, _ = load_snapshot(earlier[-1])
    if cover(products) >= 0.7 * cover(prev):
        return None
    last: dict[str, tuple[str, list]] = {}
    for f in earlier:                      # oldest to newest, so the latest non-empty wins
        try:
            ps, _ = load_snapshot(f)
        except SystemExit:
            continue
        for p in ps:
            if p.get("business_categories"):
                last[p["id"]] = (snapshot_date(f), p["business_categories"])
    filled, src = 0, set()
    for p in products:
        if not p.get("business_categories") and p["id"] in last:
            d, cats = last[p["id"]]
            p["business_categories"] = cats
            filled += 1
            src.add(d)
    print(f"build_page: export category coverage collapsed ({cover(prev):.0%} in {snapshot_date(earlier[-1])}); "
          f"carried forward categories for {filled} listings", file=sys.stderr)
    return {"filled": filled, "from": max(src) if src else "", "prev_date": snapshot_date(earlier[-1])}


def carry_dates(raw_dir: Path, current: Path, products: list[dict]) -> dict | None:
    """If the export has stopped carrying certification dates on a track, keep each certified listing's
    last displayed date from the earlier snapshots. Returns what was done, or None.

    The marketplace stopped displaying 20x certification dates on Nov 3, 2026; the export kept the
    cert_date field but left it empty. Per track, and only when date coverage on certified listings
    falls below 30% of the best earlier coverage: a listing with an earlier displayed date keeps the
    latest one; a listing first certified after that is dated from the first "FedRAMP Certified" event
    in its status history; a listing that was certified before but never displayed a date stays
    undated, as it was."""
    track = lambda p: "Rev5" if p.get("cert_type") == "Rev5" else "20x"
    certified = lambda p: str(p.get("status") or "").startswith("FedRAMP Certified")

    def cover(ps, t):
        c = [p for p in ps if certified(p) and track(p) == t]
        return sum(1 for p in c if p.get("cert_date")) / max(len(c), 1)

    cur_date = snapshot_date(current)
    earlier = [f for f in sorted(raw_dir.glob("products-*.json.gz")) if snapshot_date(f) < cur_date]
    last: dict[str, str] = {}             # id -> latest displayed cert_date
    seen_cert: set[str] = set()           # ids certified in an earlier snapshot that still had dates
    best = {"Rev5": 0.0, "20x": 0.0}      # best date coverage seen so far, per track
    since: dict[str, str] = {}            # first snapshot where the track's dates collapsed
    for f in earlier:                     # oldest to newest, so the latest non-empty date wins
        try:
            ps, _ = load_snapshot(f)
        except SystemExit:
            continue
        for t in best:
            cv = cover(ps, t)
            if best[t] and cv < 0.3 * best[t]:
                since.setdefault(t, snapshot_date(f))
            elif t not in since:
                best[t] = max(best[t], cv)
        for p in ps:
            if certified(p) and track(p) not in since:
                seen_cert.add(p["id"])
            if p.get("cert_date"):
                last[p["id"]] = p["cert_date"]
    collapsed = {t for t in best if best[t] and cover(products, t) < 0.3 * best[t]}
    if not collapsed:
        return None
    filled = from_log = 0
    for p in products:
        if p.get("cert_date") or not certified(p) or track(p) not in collapsed:
            continue
        if p["id"] in last:
            p["cert_date"] = last[p["id"]]
            filled += 1
        elif p["id"] not in seen_cert:
            first = timeline(p, track(p) == "Rev5")["first_cert"]
            if first:
                p["cert_date"] = first
                from_log += 1
    tracks = " and ".join("traditional" if t == "Rev5" else "20x" for t in sorted(collapsed, key=lambda t: t != "20x"))
    print(f"build_page: certification dates missing from the export for {tracks} listings; kept the last displayed "
          f"date for {filled}, dated {from_log} new authorizations from status history", file=sys.stderr)
    return {"filled": filled, "from_log": from_log, "tracks": tracks,
            "since": min([since.get(t, cur_date) for t in collapsed])}


def require_sponsors(raw_dir: Path, current: Path, products: list[dict], limit: int = 3) -> None:
    """Refuse to build when agency-path traditional authorizations lose their sponsoring agency.

    An agency-path authorization cannot exist without one, so a listing that named an agency in any
    earlier snapshot and names none now means the export is incomplete. The Nov 3, 2026 export did
    this to nine of them, Cloudflare for Government (23 agencies) among them. A single listing can
    lose its agencies legitimately; `limit` or more at once is treated as a data problem."""
    cur_date = snapshot_date(current)
    agency_path = lambda p: (p.get("cert_type") == "Rev5" and p.get("cert_path") == "Agency"
                             and str(p.get("status") or "").startswith("FedRAMP Certified"))
    named = lambda p: [a for a in (p.get("agency_authorizations") or []) if a and a != PMO]
    had: set[str] = set()
    for f in sorted(raw_dir.glob("products-*.json.gz")):
        if snapshot_date(f) >= cur_date:
            continue
        try:
            ps, _ = load_snapshot(f)
        except SystemExit:
            continue
        had |= {p["id"] for p in ps if agency_path(p) and named(p)}
    lost = sorted((p.get("cso") or p["id"]).strip() for p in products if agency_path(p) and p["id"] in had and not named(p))
    if len(lost) >= limit:
        sys.exit(f"build_page: {len(lost)} agency-path authorizations list no agency in this export though earlier "
                 f"exports named one (e.g. {', '.join(lost[:4])}). The export is incomplete. Not building.")


def carry_assessors(raw_dir: Path, current: Path, products: list[dict]) -> list[dict]:
    """A certified 20x listing keeps the last recognized 3PAO any earlier export named for it, until the
    export names a different recognized 3PAO. A blank, the FedRAMP PMO, or placeholder text does not
    replace it: a finished assessment doesn't un-happen because a field went empty. The export has
    blanked assessors on certified listings without notice (Perplexity, Dec 2 and Dec 16, 2026; FedFlex
    from Dec 11, 2026). Listings still in process are left as the export has them, since there the
    assessor is the provider's own statement and can legitimately be dropped. Returns what was kept."""
    def eligible(p):
        return p.get("cert_type") != "Rev5" and str(p.get("status") or "").startswith("FedRAMP Certified")
    need = {p["id"] for p in products if eligible(p) and classify_assessor(p.get("independent_assessor") or "")[0] != "3pao"}
    if not need:
        return []
    cur_date = snapshot_date(current)
    last: dict[str, tuple[str, str]] = {}
    for f in sorted(raw_dir.glob("products-*.json.gz")):       # oldest to newest, so the latest wins
        if snapshot_date(f) >= cur_date:
            continue
        try:
            ps, _ = load_snapshot(f)
        except SystemExit:
            continue
        for p in ps:
            if p["id"] in need and classify_assessor(p.get("independent_assessor") or "")[0] == "3pao":
                last[p["id"]] = (snapshot_date(f), p["independent_assessor"])
    kept = []
    for p in products:
        if p["id"] in last:
            d, raw = last[p["id"]]
            kept.append({"id": p["id"], "product": (p.get("cso") or "").strip(), "last": d,
                         "now": " ".join((p.get("independent_assessor") or "").split())})
            p["independent_assessor"] = raw
            p["_assessor_kept"] = d
    if kept:
        print(f"build_page: assessor blank or unrecognized on {len(kept)} certified 20x listings; kept the last "
              f"recognized 3PAO", file=sys.stderr)
    return kept


def carry_impact(raw_dir: Path, current: Path, products: list[dict]) -> dict | None:
    """The Nov 3, 2026 export set impact_level to "Unknown" on every listing. When most of the export
    has no impact level, each listing keeps the impact level from the latest earlier snapshot that
    had one. Listings with no earlier impact level stay Unknown. Returns what was done, or None."""
    if sum(1 for p in products if unknown_impact(p)) <= 0.5 * len(products):
        return None
    cur_date = snapshot_date(current)
    last: dict[str, tuple[str, str, str]] = {}
    since = cur_date
    for f in sorted(raw_dir.glob("products-*.json.gz")):
        if snapshot_date(f) >= cur_date:
            continue
        try:
            ps, _ = load_snapshot(f)
        except SystemExit:
            continue
        if sum(1 for p in ps if unknown_impact(p)) > 0.5 * len(ps):
            since = min(since, snapshot_date(f))
            continue
        since = cur_date                   # a later good export resets the start of the gap
        for p in ps:
            if not unknown_impact(p):
                last[p["id"]] = (snapshot_date(f), p["impact_level"], p.get("impact_level_number") or "")
    filled = 0
    for p in products:
        if unknown_impact(p) and p["id"] in last:
            _, p["impact_level"], p["impact_level_number"] = last[p["id"]]
            filled += 1
    if not filled:
        return None
    print(f"build_page: impact level missing from the export; carried forward for {filled} listings", file=sys.stderr)
    return {"filled": filled, "since": since, "from": max(d for d, _, _ in last.values())}


LEGACY_NOTE = ("From the FedRAMP Marketplace export of {date}, the last before FedRAMP stopped publishing "
               "this field for traditional authorizations.")


def load_legacy(path: Path | None) -> dict | None:
    """The frozen traditional-field record written by freeze_legacy.py, or None."""
    if not path:
        return None
    doc = json.loads(path.read_text(encoding="utf-8"))
    if not doc.get("products") or not doc.get("cutoff"):
        sys.exit(f"build_page: {path} is not a legacy record from freeze_legacy.py")
    feed = path.parent / "old-feed-history.json.gz"      # frozen beside it by freeze_old_feed_history.py
    doc["old_feed_levels"] = old_feed_levels(feed) if feed.exists() else {}
    return doc


# The level each class replaced. An old-feed level is used only when the listing's class today agrees with it.
CLASS_LEVEL = {"Class B": "Low", "Class C": "Moderate", "Class D": "High"}


def old_feed_levels(path: Path) -> dict[str, tuple[str, str]]:
    """Last impact level FedRAMP's old marketplace feed showed per listing, and the last day it showed it."""
    out = {}
    for pid, h in json.loads(gzip.decompress(path.read_bytes()))["listings"].items():
        vals = h["fields"].get("impact_level") or []
        if vals and vals[-1]["value"] not in (None, "", "Unknown"):
            out[pid] = (vals[-1]["value"], h["last"])
    return out


def apply_legacy(products: list[dict], legacy: dict | None) -> dict | None:
    """Fill traditional (Rev5) fields the export no longer carries from the frozen legacy record.

    Only a field that is empty in the current export is filled, so anything FedRAMP still publishes
    wins. Agency ATOs are filled only when the current list is empty: a list FedRAMP has shortened
    or renamed is shown as published. A listing the legacy record has no impact level for takes the one
    FedRAMP's old marketplace feed last showed, if it agrees with today's class; p["_level_until"] is the
    last day the feed showed it. Every filled field is named in p["_legacy"], which the pages
    mark with an asterisk."""
    if not legacy:
        return None
    lp = legacy["products"]
    counts = {"impact_level": 0, "agency_authorizations": 0}
    from_feed = 0
    for p in products:
        if p.get("cert_type") != "Rev5":
            continue
        f, marked = lp.get(p["id"], {"fields": {}})["fields"], []
        if unknown_impact(p) and "impact_level" in f:
            p["impact_level"] = f["impact_level"]["value"]
            if "impact_level_number" in f:
                p["impact_level_number"] = f["impact_level_number"]["value"]
            marked.append("impact_level")
        # The Nov 2 export wrote "no agencies" as [""] on many listings; that is not a kept ATO list.
        if not p.get("agency_authorizations") and any(f.get("agency_authorizations", {}).get("value", [])):
            p["agency_authorizations"] = list(f["agency_authorizations"]["value"])
            if not p.get("agency_reuse") and "agency_reuse" in f:
                p["agency_reuse"] = list(f["agency_reuse"]["value"])
            marked.append("agency_authorizations")
        if not p.get("partnering_agency") and "partnering_agency" in f:
            p["partnering_agency"] = f["partnering_agency"]["value"]
            marked.append("partnering_agency")
        for k in counts:
            counts[k] += k in marked
        level, until = legacy.get("old_feed_levels", {}).get(p["id"], ("", ""))
        if unknown_impact(p) and level and CLASS_LEVEL.get(p.get("cert_class")) == level:
            p["impact_level"], p["_level_until"] = level, until
            marked.append("impact_level")
            from_feed += 1
        if marked:
            p["_legacy"] = marked
    src = next((s for s in legacy["sources"] if s["date"] == legacy["cutoff"]), {})
    out = {"date": legacy["cutoff"], "sha256": src.get("sha256", ""), "file": src.get("file", ""), **counts,
           "impact_from_feed": from_feed}
    print(f"build_page: legacy record {legacy['cutoff']}: impact level on {counts['impact_level']}, "
          f"agency ATOs on {counts['agency_authorizations']} traditional listings; "
          f"impact level from the old feed on {from_feed}", file=sys.stderr)
    return out


def apply_pmo_dates(products: list[dict], ledger_path: Path | None) -> int:
    """Program-path and 20x listings: the date the PMO itself authorized them, from the ATO ledger.

    FedRAMP's ATO table recorded the PMO (agency 22-092) as issuing an "Initial Authorization" on each
    of these until it deleted those records on Nov 6, 2026; the old marketplace feed carried the same
    date until Nov 3. The ledger keeps both. The value is marked like any other kept field."""
    if not ledger_path or not ledger_path.exists():
        return 0
    led = json.loads(ledger_path.read_text(encoding="utf-8"))
    dates = {}
    for e in led.get("atos", []):
        if e.get("pmo"):
            s = e["sources"]
            d = (s.get("table") or {}).get("ato_date") or (s.get("legacy") or {}).get("ato_date") or ""
            if d:
                dates[e["product_id"]] = d[:10]
    n = 0
    for p in products:
        if p["id"] in dates and (p.get("cert_path") == "Program" or p.get("cert_type") != "Rev5"):
            p["pmo_auth_date"] = dates[p["id"]]
            p["_legacy"] = list(p.get("_legacy") or []) + ["pmo_auth_date"]
            n += 1
    return n


def apply_ledger_20x(products: list[dict], ledger_path: Path | None) -> dict | None:
    """20x listings: count every agency ATO FedRAMP has ever recorded for the listing, not only the ones
    today's export still shows.

    The ATO ledger keeps each agency ATO from FedRAMP's old marketplace feed, its ATO table and the daily
    exports, by agency ID. From the Nov 3, 2026 export on, FedRAMP stopped publishing several 20x agency
    ATOs (VA and EAC on ChatGPT, EAC on Gemini and Perplexity) without notice. Those are added back here
    and marked like any other kept field. The PMO (22-092) is never an agency ATO; GSA follows
    agency_skip(). Returns counts for the page, or None."""
    if not ledger_path or not ledger_path.exists():
        return None
    led = json.loads(ledger_path.read_text(encoding="utf-8"))
    by: dict[str, list[dict]] = {}
    for e in led.get("atos", []):
        if not e.get("pmo") and not e["agency_key"].startswith("name:"):
            by.setdefault(e["product_id"], []).append(e)
    filled = atos = published_with = 0
    for p in products:
        if p.get("cert_type") == "Rev5":
            continue
        skip = agency_skip(p)
        cur = [a for a in (p.get("agency_authorizations") or []) if a]
        if any(a not in skip for a in cur):
            published_with += str(p.get("status") or "").startswith("FedRAMP Certified")
        have = {agency_key(a) for a in cur}
        add = []
        for e in by.get(p["id"], []):
            name = e["agency"].split(" / ")[-1] if " / " in e["agency"] else e["agency"]
            if e["agency_key"] == GSA_ID and GSA in skip:
                continue
            if agency_key(name) not in have and agency_key(e["agency"]) not in have and not e.get("published_now"):
                add.append(name)
                have.add(agency_key(name))
        if add:
            p["_export_agencies"] = cur
            p["agency_authorizations"] = cur + add
            p["_legacy"] = list(p.get("_legacy") or []) + ["agency_authorizations"]
            p["_kept_agencies"] = add
            filled += 1
            atos += len(add)
    return {"products": filled, "atos": atos, "published_with": published_with}


def unlisted_pilots(path: Path | None, products: list[dict]) -> list[dict]:
    """20x listings in FedRAMP's old feed (frozen record) that today's export does not list."""
    if not path or not path.exists():
        return []
    ids = {p["id"] for p in products}
    return [r for r in json.loads(path.read_text(encoding="utf-8"))["pilots"] if r["id"] not in ids]


def agency_key(name: str) -> str:
    """Match agency names across exports: the Nov 3, 2026 export drops the "U.S." prefix."""
    n = " ".join(name.split())
    return re.sub(r"^(U\.S\.|US|United States)\s+", "", n, flags=re.I).lower()


def dropped_agency_atos(raw_dir: Path, current: Path, products: list[dict]) -> list[dict]:
    """Agency ATOs (PMO excluded) shown on an authorized 20x listing in an earlier snapshot and absent from
    the current one, while the listing itself is still authorized. Oldest last-seen first."""
    cur_date = snapshot_date(current)
    now = {p["id"]: p for p in products
           if p.get("cert_type") != "Rev5" and str(p.get("status") or "").startswith("FedRAMP Certified")}
    seen: dict[tuple[str, str], dict] = {}
    for f in sorted(raw_dir.glob("products-*.json.gz")):
        if snapshot_date(f) >= cur_date:
            continue
        try:
            ps, _ = load_snapshot(f)
        except SystemExit:
            continue
        for p in ps:
            if p["id"] not in now or p.get("cert_type") == "Rev5":
                continue
            for ag in p.get("agency_authorizations") or []:
                if ag and ag not in agency_skip(p):
                    k = (p["id"], agency_key(ag))
                    rec = seen.setdefault(k, {"id": p["id"], "agency": ag, "first": snapshot_date(f)})
                    rec["last"] = snapshot_date(f)
    out = []
    for (pid, ak), rec in seen.items():
        # What the export itself shows today, not the list with kept ATOs added back.
        cur = {agency_key(a) for a in (now[pid].get("_export_agencies") if "_export_agencies" in now[pid]
                                        else now[pid].get("agency_authorizations")) or [] if a}
        if ak not in cur:
            out.append({**rec, "product": (now[pid].get("cso") or "").strip(),
                        "csp": (now[pid].get("csp") or "").strip()})
    return sorted(out, key=lambda r: (r["last"], r["product"], r["agency"]))


def removal_history(pid: str, rec: dict, succ: dict | None, states: list[tuple[str, dict[str, str]]]) -> dict:
    """Snapshot-by-snapshot presence/status for a dropped listing (and its successor), plus the PMO event logs."""
    sid = succ["id"] if succ else ""
    runs: list[dict] = []
    for d, st in states:
        cur = (st.get(pid, ""), st.get(sid, "") if sid else "")
        if runs and runs[-1]["state"] == cur:
            runs[-1]["to"] = d
        else:
            runs.append({"from": d, "to": d, "state": cur})
    events = []
    for who, r in ((pid, rec), (sid, succ)):
        if not r:
            continue
        for e in r.get("event_log") or []:
            events.append({"date": str(e.get("date") or "")[:10], "id": who, "text": str(e.get("description") or e.get("category") or "")})
    events.sort(key=lambda e: (e["date"], e["id"]))
    return {"id": pid, "successor_id": sid, "runs": runs, "events": events,
            "status_date": str(rec.get("status_date") or "")[:10],
            "succ_status": str(succ.get("status") or "") if succ else "",
            "succ_impact": str(succ.get("impact_level") or "") if succ else "",
            "succ_agencies": len(succ.get("agency_authorizations") or []) if succ else 0}


# A listing that first appears after tracking began and is gone again within this many
# days is treated as a transient export record, not a removal. The Oct 20, 2026 export
# briefly carried ~20 years-old "In Process" records that were absent on Oct 16 and gone by Oct 26.
TRANSIENT_DAYS = 14


def find_removed(raw_dir: Path, current: Path, products: list[dict], grc: set[str], checks: dict | None = None) -> list[dict]:
    """Listings present in an earlier snapshot and absent from the current one, with their last-seen state.

    Each row carries "kind":
      removed     - counted as a removal
      superseded  - a current listing with the same ID plus a suffix (e.g. F1403283529 -> F1403283529A)
                    is authorized; the product is still on the marketplace under the newer listing
      relisted    - the same provider and product name are on the current export under a different ID
                    (FedRAMP's Nov 3, 2026 backend move re-issued several 20x listings this way)
      on_page     - missing from the export, but its product page on the marketplace is live
                    (checked by check_dropped.py; the export and the site disagree)
      transient   - first seen after the earliest snapshot and gone again within TRANSIENT_DAYS
    """
    checks = checks or {}
    from datetime import date as _date
    by_id = {p["id"]: p for p in products}
    cur_date = snapshot_date(current)
    first_snap = ""
    first_seen: dict[str, str] = {}
    last_seen: dict[str, tuple[str, dict]] = {}
    states: list[tuple[str, dict[str, str]]] = []   # (snapshot date, {id: status}) oldest first
    for f in sorted(raw_dir.glob("products-*.json.gz")):
        d = snapshot_date(f)
        if d >= cur_date:
            continue
        try:
            prods, _ = load_snapshot(f)
        except SystemExit:
            continue
        first_snap = first_snap or d
        states.append((d, {p["id"]: str(p.get("status") or "") for p in prods}))
        for p in prods:
            if p["id"] not in by_id:
                first_seen.setdefault(p["id"], d)
                last_seen[p["id"]] = (d, p)
    def same_key(q):
        return (provider_key(q.get("csp") or ""), name_key(q.get("cso") or ""))
    current_by_name: dict[tuple, list[dict]] = {}
    for q in products:
        current_by_name.setdefault(same_key(q), []).append(q)
    out = []
    for pid, (d, p) in last_seen.items():
        r = normalise(p, grc)
        r["last_seen"] = d
        r["first_seen"] = first_seen[pid]
        succ = sorted((q for i, q in by_id.items() if i != pid and i.startswith(pid)
                       and str(q.get("status") or "").startswith("FedRAMP Certified")), key=lambda q: q["id"])
        days = (_date.fromisoformat(d) - _date.fromisoformat(first_seen[pid])).days
        r["successor_id"] = succ[0]["id"] if succ else ""
        r["history"] = removal_history(pid, p, succ[0] if succ else None, states + [(cur_date, {i: str(q.get("status") or "") for i, q in by_id.items()})])
        r["check"] = checks.get(pid)
        twin = [q for q in current_by_name.get(same_key(p), []) if q["id"] != pid]
        if succ:
            r["kind"], r["successor"] = "superseded", succ[0].get("cso") or succ[0]["id"]
        elif twin:
            r["kind"], r["successor"], r["successor_id"] = "relisted", twin[0]["id"], twin[0]["id"]
            r["successor_status"] = str(twin[0].get("status") or "")
        elif r["check"] and r["check"].get("page") == "live":
            r["kind"], r["successor"] = "on_page", ""
        elif first_seen[pid] > first_snap and days < TRANSIENT_DAYS:
            r["kind"], r["successor"] = "transient", ""
        else:
            r["kind"], r["successor"] = "removed", ""
        out.append(r)
    out.sort(key=lambda r: (r["track"] != "20x", not r["certified"], r["product"].lower()))
    return out


FEATURE_START = "<!-- 20x-feature:start (generated by scripts/fedramp/build_page.py; do not edit by hand) -->"
FEATURE_END = "<!-- 20x-feature:end -->"

FOLD_JS = """<script>
(function () {
  function openTo(id) {
    var el = id && document.getElementById(id);
    for (; el; el = el.parentElement) if (el.tagName === 'DETAILS') el.open = true;
  }
  openTo(decodeURIComponent(location.hash.slice(1)));
  window.addEventListener('hashchange', function () { openTo(decodeURIComponent(location.hash.slice(1))); });
  window.addEventListener('beforeprint', function () {
    Array.prototype.forEach.call(document.querySelectorAll('details.more'), function (d) { d.open = true; });
  });
})();
</script>"""


FILTER_JS = """<script>
(function () {
  function vals(td) {
    if (td.hasAttribute('data-v')) return td.getAttribute('data-v').split('|').map(function (v) { return v.trim(); }).filter(Boolean);
    var c = td.cloneNode(true);
    Array.prototype.forEach.call(c.querySelectorAll('.tag'), function (t) { t.remove(); });
    return [c.textContent.replace(/\\s+/g, ' ').trim()];
  }
  Array.prototype.forEach.call(document.querySelectorAll('[data-filter]'), function (box) {
    var table = box.querySelector('table');
    var heads = Array.prototype.slice.call(table.tHead.rows[0].cells);
    var rows = Array.prototype.slice.call(table.tBodies[0].rows).filter(function (r) { return r.cells.length === heads.length; });
    if (rows.length < 2) return;
    var data = rows.map(function (r) { return Array.prototype.map.call(r.cells, vals); });
    var bar = document.createElement('div');
    bar.className = 'fbar';
    var count = document.createElement('span');
    count.setAttribute('aria-live', 'polite');
    var clear = document.createElement('button');
    clear.type = 'button';
    clear.textContent = 'Clear filters';
    clear.hidden = true;
    bar.appendChild(count);
    bar.appendChild(clear);
    box.parentNode.insertBefore(bar, box);
    var tbody = table.tBodies[0];
    rows.forEach(function (r, i) { r._d = data[i]; r._i = i; });
    var sorters = [], nSort = heads.filter(function (th) { return th.hasAttribute('data-sort'); }).length;
    function sortRows(ci, dir, num) {
      var order = rows.slice();
      if (dir) order.sort(function (x, y) {
        var a = x._d[ci][0], b = y._d[ci][0];
        if (a === '—' || b === '—') return a === b ? x._i - y._i : (a === '—' ? 1 : -1);
        if (num) { a = +a; b = +b; }
        return a === b ? x._i - y._i : (a < b ? -dir : dir);
      });
      order.forEach(function (r) { tbody.appendChild(r); });
    }
    var ctrls = heads.map(function (th, ci) {
      var label = th.textContent.trim();
      if (th.hasAttribute('data-sort')) {
        var num = th.getAttribute('data-sort-type') === 'num';
        var s = document.createElement('select');
        var neutral = th.getAttribute('data-sort') || (nSort > 1 ? 'Sort…' : '');
        if (neutral) s.add(new Option(neutral, ''));
        if (num) { s.add(new Option('High to low', '-1')); s.add(new Option('Low to high', '1')); }
        else { s.add(new Option('Oldest first', '1')); s.add(new Option('Newest first', '-1')); }
        if (th.hasAttribute('data-sort-on')) s.value = th.getAttribute('data-sort-on');
        s.className = 'flt srt';
        s.setAttribute('aria-label', 'Sort by ' + label);
        s.addEventListener('click', function (e) { e.stopPropagation(); });
        s.addEventListener('change', function () {
          sorters.forEach(function (o) { if (o !== s) o.value = ''; });
          sortRows(ci, +s.value, num);
        });
        th.appendChild(s);
        sorters.push(s);
        if (s.value) sortRows(ci, +s.value, num);
        return null;
      }
      var seen = {};
      data.forEach(function (d) { d[ci].forEach(function (v) { seen[v] = 1; }); });
      var opts = Object.keys(seen);
      var numeric = opts.every(function (v) { return v === '—' || !isNaN(+v); });
      var el;
      if (opts.length <= 30 || numeric) {
        opts.sort(function (a, b) { return numeric ? (a === '—' ? -1 : b === '—' ? 1 : a - b) : a.localeCompare(b); });
        el = document.createElement('select');
        el.add(new Option('All', ''));
        opts.forEach(function (v) { el.add(new Option(v, v)); });
      } else {
        el = document.createElement('input');
        el.type = 'search';
        el.placeholder = 'Contains…';
      }
      el.className = 'flt';
      el.setAttribute('aria-label', 'Filter by ' + label);
      el.addEventListener('click', function (e) { e.stopPropagation(); });
      el.addEventListener(el.tagName === 'SELECT' ? 'change' : 'input', apply);
      th.appendChild(el);
      return el;
    });
    function apply() {
      var shown = 0, active = false;
      ctrls.forEach(function (el) { if (!el) return; el.classList.toggle('on', !!el.value); if (el.value) active = true; });
      rows.forEach(function (r, ri) {
        var ok = ctrls.every(function (el, ci) {
          if (!el || !el.value) return true;
          var vs = data[ri][ci];
          if (el.tagName === 'SELECT') return vs.indexOf(el.value) >= 0;
          var q = el.value.toLowerCase();
          return vs.some(function (v) { return v.toLowerCase().indexOf(q) >= 0; });
        });
        r.hidden = !ok;
        if (ok) shown++;
      });
      count.textContent = active ? 'Showing ' + shown + ' of ' + rows.length : rows.length + ' rows';
      clear.hidden = !active;
    }
    clear.addEventListener('click', function () { ctrls.forEach(function (el) { if (el) el.value = ''; }); apply(); });
    apply();
  });
  Array.prototype.forEach.call(document.querySelectorAll('.hist-btn'), function (b) {
    b.addEventListener('click', function () {
      var row = document.getElementById(b.getAttribute('aria-controls'));
      var open = b.getAttribute('aria-expanded') === 'true';
      b.setAttribute('aria-expanded', open ? 'false' : 'true');
      row.hidden = open;
    });
  });
})();
</script>"""

CAROUSEL_JS = """<script>
(function () {
  var root = document.querySelector('[data-x20-carousel]');
  if (!root) return;
  var track = root.querySelector('.x20-track');
  var slides = Array.prototype.slice.call(track.children);
  var dots = root.querySelector('.x20-dots');
  var idx = 0, timer = null, paused = false;
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  slides.forEach(function (s, i) {
    var b = document.createElement('button');
    b.type = 'button';
    b.setAttribute('aria-label', 'Show figure ' + (i + 1) + ' of ' + slides.length);
    b.addEventListener('click', function () { go(i); });
    dots.appendChild(b);
  });
  function mark() {
    Array.prototype.forEach.call(dots.children, function (b, i) { b.setAttribute('aria-current', i === idx ? 'true' : 'false'); });
    slides.forEach(function (s, i) { s.setAttribute('aria-hidden', i === idx ? 'false' : 'true'); });
  }
  function go(i) { idx = (i + slides.length) % slides.length; track.scrollTo({ left: slides[idx].offsetLeft, behavior: reduce ? 'auto' : 'smooth' }); mark(); }
  root.querySelector('[data-prev]').addEventListener('click', function () { go(idx - 1); });
  root.querySelector('[data-next]').addEventListener('click', function () { go(idx + 1); });
  var t;
  track.addEventListener('scroll', function () {
    clearTimeout(t);
    t = setTimeout(function () { var w = track.clientWidth || 1; var n = Math.round(track.scrollLeft / w); if (n !== idx) { idx = n; mark(); } }, 80);
  });
  ['mouseenter', 'focusin', 'touchstart'].forEach(function (e) { root.addEventListener(e, function () { paused = true; }, { passive: true }); });
  ['mouseleave', 'focusout'].forEach(function (e) { root.addEventListener(e, function () { paused = false; }); });
  if (!reduce) timer = setInterval(function () { if (!paused && !document.hidden) go(idx + 1); }, 7000);
  mark();
})();
</script>"""


def render_feature(a: dict, store_path: Path | None = None, held_report: Path | None = None) -> str:
    """Dated carousel of headline 20x figures for the FedRAMP services page.

    Each card names the data it rests on and checks it. FedRAMP has blanked or rewritten fields without
    notice (impact levels, certified dates, agency lists on Nov 3, 2026), so a card whose data fails its
    check is not built from today's export: it keeps the last version that passed, from store_path, with
    that version's own date, and is listed in held_report so the workflow can open an issue. A card with
    no earlier version is left out and listed the same way."""
    tw, grc = a["tw_stats"], a["grc_stats"]
    asof = fmt_date(a["snapshot"])
    tm, coh = a["timing"], a["timing"]["cohort"]
    P, N, A = "pos", "", "gap"   # favourable, neutral, critical
    pipe, ns, mk = a["pipeline"], a["new_since"], a["market"]
    first = fmt_date(a["first"])
    ledger = a.get("x20_kept") is not None
    tw_cert = a["tw_cert"]
    share = lambda k, n: (k / n) if n else 0.0
    open_rows = [d for d in a["tl_rows"] if not d["r"]["pilot"]]
    dated_ok = share(coh["open_n"], coh["open_n"] + sum(1 for r in tw_cert if not r["pilot"] and not r["tl"]["start"])) >= .8
    SRC = "FedRAMP Marketplace export"
    cards = []   # (key, ok, reason, builder, where) ; builder returns (big, sub, title, tone, body, anchor, src_note)

    def add(key, ok, reason, build, page=None, src=SRC, as_of=None):
        cards.append((key, ok, reason, build, {"page": page or PAGE_PATH, "src": src, "as_of": as_of or a["snapshot"]}))

    # 1. Time to authorization, counted so that products still waiting count.
    add("time", dated_ok and coh["n"] >= 10, "status history missing on many 20x listings, or fewer than 10 listings old enough",
        lambda: (f'{coh["k"]} of {coh["n"]}', f'certified within {coh["window"]} days', "Time to certification", N,
                 f'Of the 2026-program 20x listings in the process at least {coh["window"]} days, {coh["k"]} of {coh["n"]} '
                 f'were certified within {coh["window"]}. {coh["waiting"]} are still waiting'
                 + (f', and none has been certified after day {coh["longest"]}.' if coh["longest"] is not None and coh["waiting"] and coh["longest"] < coh["window"] else '.')
                 + ' Pilot listings are left out; the pilot ran to a fixed window.', "timeline", ""))
    # 2. Fastest.
    if open_rows:
        f_ = min(open_rows, key=lambda d: d["to_auth"])
        add("fastest", dated_ok, "status history missing on many 20x listings",
            lambda: (f'{f_["to_auth"]} days', "fastest 20x certification", "Fastest to certification", P,
                     f'{f_["r"]["product"]} went from entering the 20x process to certification in {f_["to_auth"]} days.',
                     "timeline", ""))
    # 3. Momentum: first authorizations in the last 30 days.
    rf = a["recent_first"]
    rf_grc = sum(1 for r in rf if r["grc"])
    add("recent", dated_ok and bool(rf), "status history missing, or no first certifications in the last 30 days",
        lambda: (str(len(rf)), "first-time 20x certifications in 30 days", "Momentum", P,
                 f'{len(rf)} products received their first 20x certification in the 30 days to {asof}, '
                 + ("none of them from a GRC or compliance-automation vendor." if rf_grc == 0 else
                    f'{rf_grc} of them from GRC or compliance-automation vendors.')
                 + f' Examples: {", ".join(r["product"] for r in sorted(rf, key=lambda r: r["tl"]["first_cert"], reverse=True)[:3])}.',
                 "timeline", ""))
    # 4. Demand.
    add("queue", dated_ok and pipe["n"] > 0, "queue empty or its entry dates missing",
        lambda: (f'{pipe["n"]}', "products in the 20x queue", "Demand", P,
                 f'{pipe["n"]} cloud products are working toward a 20x certification, '
                 f'{a["pipeline_recent"]} of them added in the last 30 days.', "pipeline", ""))
    # 5. Share of new authorizations.
    tot_new = ns["Rev5"] + ns["20x"]
    n_dated = sum(1 for r in tw_cert if r["date"])
    if tot_new:
        sh = ns["20x"] / tot_new
        frac = "1 in 4" if .22 <= sh < .28 else ("1 in 3" if .3 <= sh < .37 else ("1 in 5" if .18 <= sh < .22 else f'{sh:.0%}'))
        add("share", share(n_dated, len(tw_cert)) >= .9, "certified dates missing on 20x listings",
            lambda: (frac, "new FedRAMP certifications came through 20x", "Share of new certifications", N,
                     f'{ns["20x"]} of the {tot_new} products certified since {first} took the 20x route.', "monthly", ""))
    # 6. Class C. Classes are not impact levels (CR26: "Agencies should not treat Certification Classes as
    # one-for-one replacements for Low, Moderate, or High impact levels"), so the card states the class only.
    cc = a["x20_class_c"]
    class_top = "the highest class any 20x product holds" if not any(r["cls"] == "Class D" for r in tw_cert) else "one of the upper classes"
    add("class_c", share(a["x20_classed"], len(tw_cert)) >= .8 and bool(cc), "class missing on many 20x listings",
        lambda: (str(len(cc)), "20x certifications at Class C", "Highest class issued", N,
                 f'{len(cc)} of the {len(tw_cert)} certified 20x products hold Class C, {class_top}. '
                 f'{sum(1 for r in cc if r["pilot"])} of them were first certified in the pilot. '
                 'FedRAMP says a class indicates the level of assurance, not an impact level.', "by-class", ""))
    # 7. Agency adopters. Agencies whose only 20x ATO FedRAMP no longer publishes are marked *.
    ad = a["agency_adopters"]
    def kept_only(d):
        return all(d["agency"] in r["kept_agencies"] for r in d["x20"])
    if ad:
        cur = [d for d in ad if not kept_only(d)]
        old = [d for d in ad if kept_only(d)]
        def names(ds):
            ns_ = ["the " + d["agency"] for d in ds]
            return ns_[0] if len(ns_) == 1 else ", ".join(ns_[:-1]) + " and " + ns_[-1]
        def adopters():
            body = (f'{names(cur)[0].upper() + names(cur)[1:]} {"relies" if len(cur) == 1 else "rely"} on 20x products.' if cur
                    else 'No agency ATO on a 20x product is in FedRAMP\'s current data.')
            if old:
                body += (f' FedRAMP\'s earlier data also showed {names(old)}'
                         + (f', the heaviest FedRAMP user with {old[0]["rev5"]} traditional ATOs,' if len(old) == 1 and old[0]["rev5"] >= max(d["rev5"] for d in ad) else '')
                         + ' on one*.')
            return (f'{len(ad)}', "agencies have relied on a 20x product" + (f' ({len(old)}*)' if old else ''),
                    "Agency adopters", N, body, "agencies",
                    '* FedRAMP published this ATO only in its old marketplace feed and no longer publishes it.' if old else "")
        add("adopters", ledger, "ATO ledger not available", adopters)
    # 8. Pilots still waiting.
    if tm["pilot_n"]:
        add("pilots", ledger and tm["pilot_wait_n"] > 0, "ATO ledger not available, or every pilot listing has an agency",
            lambda: (f'{tm["pilot_wait_n"]} of {tm["pilot_n"]}', "pilot certifications without an agency ATO", "Pilot follow-through", A,
                     f'{tm["pilot_wait_n"]} of the {tm["pilot_n"]} products first certified in the 20x pilot have no agency ATO on record, '
                     f'a median {round(tm["pilot_since_median"])} days after certification.', "timeline", ""))
    # 9. AI in the queue.
    if pipe["n"]:
        add("ai", share(a["pipeline_tagged"], pipe["n"]) >= .8, "business categories missing on the queue",
            lambda: (f'{a["pipeline_ai"]} of {pipe["n"]}', "20x queue listings their providers tag as AI", "What is coming", N,
                     f'Providers tag {a["pipeline_ai"]} of the {pipe["n"]} products in the 20x queue as artificial intelligence. '
                     f'Not every AI product carries the tag, so the true number may be higher. '
                     f'The first wave of 20x was dominated by compliance tools.', "pipeline", ""))
    # 10. GRC vendors.
    add("grc", ledger and grc["n"] > 0, "ATO ledger not available",
        lambda: (f'{grc["with"]} of {grc["n"]}', "GRC vendors' 20x certifications with an agency customer", "GRC tools",
                 A if grc["with"] == 0 else N,
                 f'The compliance-automation vendors selling 20x readiness hold {grc["n"]} 20x certifications. '
                 f'{"None has" if grc["with"] == 0 else str(grc["with"]) + (" has" if grc["with"] == 1 else " have")} an agency customer on it yet.',
                 "grc-adoption", ""))
    # 11. FedRAMP at scale. ATOs filled from FedRAMP's earlier data are counted and marked *.
    top = mk["top"]
    add("scale", mk["atos"] > 0, "no agency ATOs in the export",
        lambda: (f'{mk["atos"]:,}', f'agency ATOs across {mk["products"]} certified products', "FedRAMP at scale", N,
                 f'The most relied-on product on the marketplace is {top["product"]} ({top["csp"]}), with {top["n_agencies"]} agencies.'
                 + (f' {mk["legacy_atos"]:,} of the ATOs are kept from FedRAMP\'s earlier data*.' if mk["legacy_atos"] else ''),
                 "agencies",
                 f'* The marketplace export stopped publishing these on November 3, 2026; they are its last published values.' if mk["legacy_atos"] else ""))
    # 12. Attrition: real removals only (relisted, superseded and brief appearances are not counted).
    rm20 = [r for r in a.get("removed", []) if r["track"] == "20x" and r["kind"] == "removed"]
    if rm20:
        add("removed", True, "",
            lambda: (str(len(rm20)), "20x listing removed from the marketplace" if len(rm20) == 1 else "20x listings removed from the marketplace",
                     "Attrition", A,
                     (f'One 20x listing, {rm20[0]["product"]}, has dropped off the marketplace since tracking began, '
                      + ('after certification.' if rm20[0]["certified"] else 'before certification.') if len(rm20) == 1 else
                      f'{len(rm20)} 20x listings have dropped off the marketplace since tracking began, '
                      f'{sum(1 for r in rm20 if r["certified"])} of them after certification.')
                     + ' Listings re-issued under a new marketplace ID are not counted.',
                     "removed", ""))

    # 13-14. What buyers ask for: SAM.gov notices since 20x Moderate became obtainable. These link to the
    # solicitations page and carry their own source and date.
    sam = a.get("sam")
    if sam is not None:
        sam_ok = sam["ok"] and sam["fr"] >= 20
        sam_why = sam["why"] or "fewer than 20 opportunities citing FedRAMP since the window opened"
        since = fmt_date(sam["since"])
        sam_kw = dict(page="/fedramp-solicitations/", src="SAM.gov Contract Opportunities", as_of=sam["as_of"])
        add("sam_20x", sam_ok, sam_why,
            lambda: (f'{sam["x"]} of {sam["fr"]}', "SAM.gov opportunities citing FedRAMP mention 20x", "What buyers ask for",
                     A if sam["x"] == 0 else N,
                     f'Since {since}, when 20x became obtainable at Moderate, {sam["fr"]} contract opportunities on SAM.gov '
                     f'cited FedRAMP in the notice text. '
                     + ("None mentioned 20x." if sam["x"] == 0 else f'{sam["x"]} mentioned 20x.'),
                     "since-20x", ""), **sam_kw)
        add("sam_level", sam_ok, sam_why,
            lambda: (f'{sam["lvl"]} of {sam["fr"]}', "name a FedRAMP impact level", "How buyers word it", N,
                     f'Of the {sam["fr"]} SAM.gov opportunities citing FedRAMP in the notice text since {since}, '
                     f'{sam["lvl"]} named an impact level, most often {sam["top_level"]}. '
                     f'The other {sam["fr"] - sam["lvl"]} asked for FedRAMP without saying which.',
                     "since-20x", ""), **sam_kw)

    store = {}
    if store_path and store_path.exists():
        store = json.loads(store_path.read_text(encoding="utf-8")).get("cards", {})
    held, slides = [], []
    for key, ok, reason, build, where in cards:
        if ok:
            big, sub, title, tone, body, anchor, note = build()
            store[key] = {"as_of": where["as_of"], "slide": [big, sub, title, tone, body, anchor, note],
                          "page": where["page"], "src": where["src"]}
            slides.append((big, sub, title, tone, body, anchor, note, where["as_of"], False, where["page"], where["src"]))
        elif key in store:
            v = store[key]
            slides.append((*v["slide"], v["as_of"], True, v.get("page", where["page"]), v.get("src", where["src"])))
            held.append({"card": key, "reason": reason, "showing": v["as_of"]})
        else:
            held.append({"card": key, "reason": reason, "showing": None})
    if store_path:
        store_path.write_text(json.dumps({"cards": store}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    if held_report:
        held_report.write_text("\n".join(
            [f"- **{h['card']}**: {h['reason']}. " + (f"Showing the version from {h['showing']}." if h["showing"] else "Left out: no earlier version.")
             for h in held]) + ("\n" if held else ""), encoding="utf-8")
    for h in held:
        print(f"build_page: carousel card '{h['card']}' held ({h['reason']})", file=sys.stderr)
    a["cards_held"] = [h["card"] for h in held]

    items = []
    for i, (big, sub, title, tone, body, anchor, note, when, was_held, page, source) in enumerate(slides):
        src = f'{source} · as of {fmt_date(when)}' + ((' · not updated since: the current export lacks the data' if source == SRC else
                                                      ' · not updated since: the current data fails its check') if was_held else '')
        items.append(
            f'<div class="x20-slide" role="group" aria-roledescription="slide" aria-label="{i + 1} of {len(slides)}">'
            f'<div class="x20-big{" " + tone if tone else ""}">{esc(big)}<small>{esc(sub)}</small></div>'
            f'<div><h3>{esc(title)}</h3><p>{esc(body)}</p>'
            f'<p><a href="{page}#{anchor}">See the data</a></p>'
            + (f'<p class="x20-src">{esc(note)}</p>' if note else '') +
            f'<p class="x20-src">{esc(src)}</p></div></div>')
    return (f'{FEATURE_START}\n'
            f'<section class="x20-data" aria-labelledby="x20-data-h">\n'
            f'  <div class="x20-data-head"><h2 id="x20-data-h">20x, by the numbers</h2>'
            f'<span class="x20-asof">As of {asof} · updated from the FedRAMP Marketplace</span></div>\n'
            f'  <div class="x20-carousel" data-x20-carousel aria-roledescription="carousel" aria-label="20x figures">\n'
            f'    <div class="x20-track" tabindex="0">{"".join(items)}</div>\n'
            f'    <div class="x20-controls"><div class="x20-dots" role="group" aria-label="Choose a figure"></div>'
            f'<div class="x20-nav"><button type="button" data-prev aria-label="Previous figure">Previous</button>'
            f'<button type="button" data-next aria-label="Next figure">Next</button></div></div>\n'
            f'  </div>\n'
            f'  <p class="x20-more"><a href="{PAGE_PATH}">All of the 20x adoption data, with method notes and a CSV download</a></p>\n'
            f'</section>\n{CAROUSEL_JS}\n{FEATURE_END}')


def sam_stats(path: Path | None, today: str) -> dict | None:
    """Figures for the SAM.gov carousel cards, counted the way /fedramp-solicitations/ counts them: notices
    posted on or after the tracker's post-20x date, grouped into opportunities, each opportunity taking the
    strongest language any of its notices used. Returns ok=False with a reason when the data can't be trusted."""
    if not path:
        return None
    bad = lambda why, as_of="": {"ok": False, "why": why, "as_of": as_of, "since": "", "fr": 0, "lvl": 0, "x": 0, "top_level": ""}
    if not path.exists():
        return bad("SAM.gov data file missing")
    d = json.loads(path.read_text(encoding="utf-8"))
    as_of = (d.get("generated") or "")[:10]
    need = {"Bucket", "FedRAMPLevels", "PostedDate", "OpportunityKey"}
    if need - set(d.get("fields") or []) or not d.get("rows") or not d.get("buckets"):
        return bad("SAM.gov data lacks the fields the cards read", as_of)
    if not as_of or (datetime.fromisoformat(today) - datetime.fromisoformat(as_of)).days > 21:
        return bad(f"SAM.gov data is more than three weeks old (generated {as_of or 'unknown'})", as_of)
    rank = {b: i for i, b in enumerate(d["buckets"])}
    since = d.get("post20x") or "2026-08-31"
    notices = [dict(zip(d["fields"], r)) for r in d["rows"]]
    notices = [n for n in notices if n["Bucket"] in rank]

    def count(lo: str, hi: str = "9999-12-31") -> dict:
        opps = {}
        for n in notices:
            if not (lo <= n["PostedDate"] < hi):
                continue
            o = opps.setdefault(n["OpportunityKey"], {"b": n["Bucket"], "lv": set(), "il": set(), "fisma": False,
                                                      "state": False, "x20": False})
            if rank[n["Bucket"]] < rank[o["b"]]:
                o["b"] = n["Bucket"]
            o["lv"] |= {x for x in (n["FedRAMPLevels"] or "").split(";") if x}
            o["il"] |= {x for x in (n.get("DoDIL") or "").split(";") if x}
            o["fisma"] |= bool(n.get("FISMALevels")) or n["Bucket"].startswith("FISMA")
            o["state"] |= n["Bucket"].startswith("StateRAMP")
            o["x20"] |= n["Bucket"] == "FedRAMP 20x"
        fr = [o for o in opps.values() if o["b"].startswith("FedRAMP")]
        # Every framework or level an opportunity's notices name; one opportunity can count under several.
        refs = Counter()
        for o in opps.values():
            if o["b"].startswith("FedRAMP"):
                refs.update(f"FedRAMP {x.capitalize()}" for x in o["lv"])
                if not o["lv"]:
                    refs["FedRAMP, no level named"] += 1
            refs.update(f"DoD {x}" for x in o["il"])
            refs["FISMA"] += o["fisma"]
            refs["StateRAMP / GovRAMP"] += o["state"]
        refs["FedRAMP 20x"] = sum(o["x20"] for o in opps.values())
        refs = Counter({k: v for k, v in refs.items() if v or k == "FedRAMP 20x"})
        return {"refs": refs, "fr": len(fr), "lvl": sum(1 for o in fr if o["lv"]), "x": sum(1 for o in fr if o["b"] == "FedRAMP 20x"),
                "sig": sum(1 for o in opps.values() if o["b"] != "Cloud/SaaS, no framework"),
                "levels": Counter(x for o in fr for x in o["lv"])}

    last = max(n["PostedDate"] for n in notices)
    per = [p for p in (d.get("periods") or []) if p.get("start") and p["start"] <= as_of]
    periods = []
    for i, p in enumerate(per):
        end = per[i + 1]["start"] if i + 1 < len(per) else "9999-12-31"
        # same end date as /fedramp-solicitations/: the day before the next period, or the data date if still open
        last_day = as_of if end > as_of else (datetime.fromisoformat(end) - timedelta(days=1)).strftime("%Y-%m-%d")
        days = max(1, (datetime.fromisoformat(last_day) - datetime.fromisoformat(p["start"])).days + 1)
        periods.append({**{k: p.get(k, "") for k in ("label", "note", "source", "start")},
                        "last": last_day, "days": days, "open": end > as_of, **count(p["start"], end)})
    w = count(since)
    return {"ok": True, "why": "", "as_of": as_of, "since": since, "last": last, "fr": w["fr"], "lvl": w["lvl"],
            "x": w["x"], "sig": w["sig"], "top_level": (w["levels"].most_common(1)[0][0].capitalize() if w["levels"] else ""),
            "refs": w["refs"],
            "all": count(d.get("startDate") or "0000"), "start": d.get("startDate") or "", "periods": periods}


def inject_feature(target: Path, html_: str) -> bool:
    text = target.read_text(encoding="utf-8")
    i, j = text.find(FEATURE_START), text.find(FEATURE_END)
    if i < 0 or j < 0 or j < i:
        print(f"build_page: {target} has no 20x-feature markers; carousel not written", file=sys.stderr)
        return False
    new = text[:i] + html_ + text[j + len(FEATURE_END):]
    if new != text:
        target.write_text(new, encoding="utf-8")
    return True



HOME_MARKS = {k: (f"<!-- 20x-home-{k}:start (generated by scripts/fedramp/build_page.py; do not edit by hand) -->",
                  f"<!-- 20x-home-{k}:end -->") for k in ("slide", "strip")}
HOME_TILES = ("ai", "time", "sam_20x")   # carousel cards reused on the homepage, after the adoption figure


def render_home(a: dict, store_path: Path, held_report: Path | None = None) -> dict[str, str]:
    """Homepage hero slide and figure strip. Runs after render_feature and reads the cards it stored, so a
    card held back on fedramp.html shows the same last good version, with its own date, here too."""
    store = json.loads(store_path.read_text(encoding="utf-8"))
    cards, tw = store["cards"], a["tw_stats"]
    if a.get("x20_kept") is not None and tw["n"]:
        kept = sum(1 for r in a["tw_cert"] if r["n_agencies"] and r["n_agencies"] == len(r["kept_agencies"]))
        cards["home_adoption"] = {
            "as_of": a["snapshot"], "page": PAGE_PATH, "src": "FedRAMP Marketplace export",
            "slide": [f'{tw["with"]} of {tw["n"]}', "certified 20x products have an agency ATO on record" + ("*" if kept else ""),
                      "", "", "", "agencies",
                      (f'* Includes {kept} {"product whose only agency ATO" if kept == 1 else "products whose only agency ATOs"} '
                       f'FedRAMP no longer publishes.') if kept else ""]}
        store_path.write_text(json.dumps(store, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    elif held_report:
        with held_report.open("a", encoding="utf-8") as f:
            f.write("- **home_adoption** (homepage): ATO ledger not available.\n")
    lead = cards.get("home_adoption")
    tiles = [cards[k] for k in ("home_adoption", *HOME_TILES) if k in cards]

    def tile(c: dict) -> str:
        big, sub, _, _, _, anchor, _ = c["slide"]
        if c is cards.get("time"):   # the carousel's body text explains the denominator; a tile has to say it itself
            days = re.search(r"\d+", sub).group()
            sub = f"2026-program 20x listings at least {days} days in process were {sub}"
        return (f'      <li><a href="{c["page"]}#{anchor}"><b>{esc(big)}</b><span>{esc(sub)}</span>'
                f'<small>{esc(c["src"].replace(" export", ""))}, {fmt_date(c["as_of"])}</small></a></li>')

    note = lead["slide"][6] if lead else ""
    strip = ('    <ul class="home20x__stats">\n' + "\n".join(tile(c) for c in tiles) + "\n    </ul>"
             + (f'\n    <p class="home20x__note">{esc(note)}</p>' if note else ""))
    slide = ""
    if lead:
        slide = (f'              <div class="slide-img home20x-panel">\n'
                 f'                <b>{esc(lead["slide"][0])}</b>\n'
                 f'                <em>{esc(lead["slide"][1])}</em>\n'
                 f'                <small>FedRAMP Marketplace, {fmt_date(lead["as_of"])}{". " + esc(note) if note else ""}</small>\n'
                 f'              </div>')
    return {"slide": slide, "strip": strip}


def inject_home(target: Path, parts: dict[str, str]) -> None:
    text = new = target.read_text(encoding="utf-8")
    for key, body in parts.items():
        start, end = HOME_MARKS[key]
        i, j = new.find(start), new.find(end)
        if i < 0 or j < i:
            print(f"build_page: {target} has no 20x-home-{key} markers; not written", file=sys.stderr)
        elif body:
            new = new[:i] + start + "\n" + body + "\n" + new[j:]
    if new != text:
        target.write_text(new, encoding="utf-8")


def write_og_card(a: dict, out: Path) -> None:
    """Social preview image for the page, regenerated from the same numbers on every build.
    Needs Playwright + Chromium (installed by the workflow); without them the old card is kept."""
    try:
        from og_card import render_png, x20_card_html
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from og_card import render_png, x20_card_html
    tw, grc = a["tw_stats"], a["grc_stats"]
    stats = [(str(tw["n"]), "20x certifications", False),
             (str(tw["with"]), "with an agency ATO", tw["with"] * 4 < tw["n"]),
             (f'{grc["with"]} of {grc["n"]}', "GRC-vendor certifications with an agency customer", grc["with"] == 0)]
    title = "FedRAMP 20x agency adoption, by the numbers"
    footer = f'FedRAMP Marketplace data, {fmt_date(a["snapshot"])} · archstonesecurity.com'
    card = x20_card_html(title, stats, footer)
    key_file = out.with_name(out.name + ".sha256")   # re-render only when the card content changes
    key = hashlib.sha256(card.encode()).hexdigest()
    if out.exists() and key_file.exists() and key_file.read_text().strip() == key:
        return
    try:
        render_png(card, out)
        key_file.write_text(key + "\n")
    except Exception as e:                       # never fail the page build over the preview image
        print(f"build_page: preview card not rendered ({e.__class__.__name__}: {e}); keeping {out.name}",
              file=sys.stderr)


def write_csv(a: dict, path: Path) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["snapshot", "id", "provider", "product", "cert_type", "status", "class", "impact",
                "authorized", "grc_vendor", "grc_self_tagged", "agency_count", "agencies", "assessor"])
    for p in sorted(a["tw_cert"], key=lambda r: (r["date"] or "9999", r["product"].lower())):
        w.writerow([a["snapshot"], p["id"], p["csp"], p["product"], p["cert_type"], p["status"], p["cls"],
                    p["impact"], p["date"], "yes" if p["grc"] else "no", "yes" if p["grc_tag"] else "no", p["n_agencies"],
                    "; ".join(p["agencies"]), p["assessor"]])
    path.write_text(buf.getvalue(), encoding="utf-8")


def write_pipeline_csv(a: dict, path: Path) -> None:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["snapshot", "id", "provider", "product", "marketplace_label", "status", "entered", "assessor", "notes"])
    for p in a["pipeline_rows"]:
        w.writerow([a["snapshot"], p["id"], p["csp"], p["product"], "Traditional" if p["track"] == "Rev5" else "20x",
                    p["status"], p["entered"], p["assessor"], "; ".join(p["notes"])])
    path.write_text(buf.getvalue(), encoding="utf-8")


# Carousel figures recorded per snapshot, so diff_snapshots.py can flag one that moves overnight.
CARD_FIELDS = ["card_time_k", "card_time_n", "card_time_waiting", "card_fastest_days", "card_recent_first",
               "card_share_20x", "card_share_total", "card_class_c", "card_adopters", "card_adopters_legacy",
               "card_pilots_waiting", "card_pilots_n", "card_queue_ai", "card_scale_atos", "card_scale_legacy_atos",
               "cards_held"]


def card_values(a: dict) -> dict:
    coh, tm, ns = a["timing"]["cohort"], a["timing"], a["new_since"]
    open_rows = [d for d in a["tl_rows"] if not d["r"]["pilot"]]
    ad = a["agency_adopters"]
    legacy_ad = sum(1 for d in ad if all(d["agency"] in r["kept_agencies"] for r in d["x20"]))
    return {
        "card_time_k": coh["k"], "card_time_n": coh["n"], "card_time_waiting": coh["waiting"],
        "card_fastest_days": min((d["to_auth"] for d in open_rows), default=""),
        "card_recent_first": len(a["recent_first"]),
        "card_share_20x": ns["20x"], "card_share_total": ns["Rev5"] + ns["20x"],
        "card_class_c": len(a["x20_class_c"]),
        "card_adopters": len(ad), "card_adopters_legacy": legacy_ad,
        "card_pilots_waiting": tm["pilot_wait_n"], "card_pilots_n": tm["pilot_n"],
        "card_queue_ai": a["pipeline_ai"],
        "card_scale_atos": a["market"]["atos"], "card_scale_legacy_atos": a["market"]["legacy_atos"],
        "cards_held": ";".join(a.get("cards_held", [])),
    }


def update_history(a: dict, digest: str, path: Path) -> None:
    fields = ["snapshot", "sha256", "records", "x20_authorized", "x20_with_agency", "x20_agency_atos",
              "grc_authorized", "grc_with_agency", "x20_in_process", "rev5_since_first_20x",
              "rev5_since_with_agency", "x20_removed_total"] + CARD_FIELDS
    rows = []
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            rows = [r for r in csv.DictReader(f) if r["snapshot"] != a["snapshot"]]
    rows.append({
        "snapshot": a["snapshot"], "sha256": digest, "records": a["records"],
        "x20_authorized": a["tw_stats"]["n"], "x20_with_agency": a["tw_stats"]["with"],
        "x20_agency_atos": a["tw_stats"]["atos"], "grc_authorized": a["grc_stats"]["n"],
        "grc_with_agency": a["grc_stats"]["with"], "x20_in_process": a["pipeline"]["n"],
        "rev5_since_first_20x": a["rev5_since"]["n"], "rev5_since_with_agency": a["rev5_since"]["with"],
        "x20_removed_total": sum(1 for r in a.get("removed", []) if r["track"] == "20x" and r["kind"] == "removed"),
        **card_values(a),
    })
    rows.sort(key=lambda r: r["snapshot"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n", restval="")   # older rows predate the card columns
        w.writeheader()
        w.writerows(rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--snapshot", required=True, type=Path)
    ap.add_argument("--grc", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--history", type=Path)
    ap.add_argument("--feature-target", type=Path, help="page to write the dated 20x carousel into (between markers)")
    ap.add_argument("--home-target", type=Path, help="homepage to write the 20x slide and strip into (needs --carousel-store)")
    ap.add_argument("--assessors", type=Path, help="FedRAMP-recognized assessor list (data/fedramp/assessors.json)")
    ap.add_argument("--nav-source", type=Path, help="page whose top navigation is copied (the homepage)")
    ap.add_argument("--ai", type=Path, help="AI provider classification list (applied to 20x only)")
    ap.add_argument("--raw-dir", type=Path, help="directory of earlier snapshots, to find listings removed since")
    ap.add_argument("--dropped-checks", type=Path, help="product-page checks from check_dropped.py (optional)")
    ap.add_argument("--legacy", type=Path, help="frozen traditional fields from freeze_legacy.py (data/fedramp/legacy/)")
    ap.add_argument("--ato-ledger", type=Path, help="data/fedramp/ato-ledger.json, for the PMO's own authorization dates")
    ap.add_argument("--old-feed-20x", type=Path, help="data/fedramp/legacy/20x-old-feed-listings.json")
    ap.add_argument("--carousel-store", type=Path, help="last good version of each carousel card (data/fedramp/carousel.json)")
    ap.add_argument("--carousel-held", type=Path, help="write a Markdown list of carousel cards held back to this file")
    ap.add_argument("--sam-data", type=Path, help="fedramp-solicitations/data.json, for the SAM.gov carousel cards")
    ap.add_argument("--checked", help="date the marketplace was last checked (YYYY-MM-DD); defaults to the snapshot date")
    args = ap.parse_args()

    load_assessors(args.assessors)
    load_genuine_gsa(args.ato_ledger)
    products, digest = load_snapshot(args.snapshot)
    snap = snapshot_date(args.snapshot)
    grc_feed = json.loads(args.grc.read_text())
    grc = {provider_key(s) for s in grc_feed["providers"]}
    ai: set[str] = set()
    if args.ai:
        ai_feed = json.loads(args.ai.read_text())
        ai = {provider_key(s) for s in ai_feed["providers"]}
    legacy = apply_legacy(products, load_legacy(args.legacy))
    apply_pmo_dates(products, args.ato_ledger)
    x20_kept = apply_ledger_20x(products, args.ato_ledger)
    carried = carry_categories(args.raw_dir, args.snapshot, products) if args.raw_dir else None
    dates_carried = carry_dates(args.raw_dir, args.snapshot, products) if args.raw_dir else None
    impact_carried = carry_impact(args.raw_dir, args.snapshot, products) if args.raw_dir else None
    assessors_kept = carry_assessors(args.raw_dir, args.snapshot, products) if args.raw_dir else []
    require_impact(products)
    if args.raw_dir:
        require_sponsors(args.raw_dir, args.snapshot, products)
    rows = [normalise(p, grc, ai) for p in products]
    a = analyse(rows, snap)
    a["checked"] = args.checked or snap
    a["carried"] = carried
    a["legacy"] = legacy
    a["x20_kept"] = x20_kept
    a["unlisted_pilots"] = unlisted_pilots(args.old_feed_20x, products)
    a["dates_carried"] = dates_carried
    a["impact_carried"] = impact_carried
    a["assessors_kept"] = assessors_kept
    a["gsa_pmo"] = any(GSA in (p.get("agency_authorizations") or []) and GSA in agency_skip(p) for p in products)
    a["dropped_atos"] = dropped_agency_atos(args.raw_dir, args.snapshot, products) if args.raw_dir else []
    a["grc_date"] = grc_feed.get("updated") or snap
    checks = {}
    if args.dropped_checks and args.dropped_checks.exists():
        checks = json.loads(args.dropped_checks.read_text()).get("listings", {})
    a["removed"] = find_removed(args.raw_dir, args.snapshot, products, grc, checks) if args.raw_dir else []
    snaps = sorted(args.raw_dir.glob("products-*.json.gz")) if args.raw_dir else []
    a["tracking_since"] = snapshot_date(snaps[0]) if snaps else ""

    built = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    a["sam"] = sam_stats(args.sam_data, built[:10])
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "index.html").write_text(render(a, digest, built, read_nav(args.nav_source)), encoding="utf-8")
    write_csv(a, args.out / "20x-products.csv")
    write_pipeline_csv(a, args.out / "20x-pipeline.csv")
    write_og_card(a, args.out / "og.png")
    if args.feature_target:
        inject_feature(args.feature_target, render_feature(a, args.carousel_store, args.carousel_held))
        if args.home_target and args.carousel_store:
            inject_home(args.home_target, render_home(a, args.carousel_store, args.carousel_held))
    if args.history:
        update_history(a, digest, args.history)

    print(f"build_page: {snap}: {a['tw_stats']['n']} 20x authorized, {a['tw_stats']['with']} with agency; "
          f"GRC {a['grc_stats']['with']}/{a['grc_stats']['n']}; pipeline {a['pipeline']['n']}")


if __name__ == "__main__":
    main()
