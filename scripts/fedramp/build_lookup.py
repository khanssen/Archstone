#!/usr/bin/env python3
"""Build /fedramp-lookup/: a searchable list of every FedRAMP Marketplace listing with a usability chart per listing.

Reads the latest marketplace snapshot, the hand-maintained rules
(data/fedramp/usability-rules.json) and corrections/disclosures
(data/fedramp/lookup-overrides.json), assigns each listing one rules case,
and writes:

  <out>/listings.json   slim per-listing data plus the rules the page renders
  <out>/index.html      the page itself, with the homepage navigation copied in

The verdicts are decided here, not in the browser, so they can be tested and
reviewed in a diff. The page only displays them.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_page as bp  # noqa: E402  (shared loaders, nav and assessor matching)

PAGE_PATH = "/fedramp-lookup/"
STATES = {"lev", "dec", "no", "wait"}
OVERRIDABLE = ("cert_type", "cert_class", "impact_level", "status")
LEVEL_CASE = {"High": "trad_high", "Moderate": "trad_mod", "Low": "trad_low", "LI-SaaS": "trad_low"}


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------

def load_rules(path: Path) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    rows = [r["key"] for r in rules["rows"]]
    if set(rules["states"]) != STATES:
        sys.exit(f"build_lookup: rules states must be exactly {sorted(STATES)}")
    for r in rules["rows"]:
        if set(r["cite"]) != {"trad", "20x", "hosted"}:
            sys.exit(f"build_lookup: row {r['key']} needs a 'trad', a '20x' and a 'hosted' citation")
    if "hosted" not in rules["cases"] or not all(rules.get(k) for k in ("hosted_banner", "host_banner", "pilot_banner", "class_a_banner")):
        sys.exit("build_lookup: rules need a 'hosted' case and hosted_banner, host_banner, pilot_banner and class_a_banner")
    for name, case in rules["cases"].items():
        missing = set(rows) - set(case)
        extra = set(case) - set(rows)
        if missing or extra:
            sys.exit(f"build_lookup: case {name} rows mismatch (missing {sorted(missing)}, extra {sorted(extra)})")
        for k, (state, note) in case.items():
            if state not in STATES or not note.strip():
                sys.exit(f"build_lookup: case {name} row {k} has state {state!r} or an empty note")
    return rules


def is_trad(cert_type: str) -> bool:
    return cert_type == "Rev5"


def assign_case(r: dict) -> tuple[str, str]:
    """Rules case for an (already corrected) listing.

    Track decides before class: anything that is not the traditional (Rev5) track is
    judged as 20x, so an unexpected new track label can never earn a CUI tick.
    """
    status = r["status"]
    if status == "Legacy FedRAMP Ready":
        return "legacy_ready", ""
    if not status.startswith("FedRAMP Certified"):
        return "not_certified", ""
    if is_trad(r["cert_type"]):
        if r["impact_level"] in LEVEL_CASE:
            return LEVEL_CASE[r["impact_level"]], ""
        # No impact level listed: the class label alone doesn't establish the baseline.
        return "trad_unknown", ""
    letter = (r["cert_class"] or "").replace("Class", "").strip()
    # Pilot listings were certified before classes existed and later relabeled; they get their own cases.
    if r["cert_type"] == "20x Pilot" and letter in ("B", "C"):
        return f"x20p_{letter}", ""
    return (f"x20_{letter}", "") if letter in ("A", "B", "C", "D") else ("x20_unknown", "")


# --------------------------------------------------------------------------
# Listings
# --------------------------------------------------------------------------

def track_label(cert_type: str) -> str:
    return bp.trk(cert_type) if cert_type else "Unknown"


def build_listings(products: list[dict], rules: dict, ov: dict) -> list[dict]:
    overrides, disclosures = ov.get("overrides", {}), ov.get("disclosures", {})
    ids = {p["id"] for p in products}
    for k in list(overrides) + list(disclosures):
        if k not in ids:
            print(f"build_lookup: {k} in lookup-overrides.json is not in this snapshot", file=sys.stderr)

    out = []
    for p in products:
        rec = {f: (p.get(f) or "") for f in OVERRIDABLE}
        corrected = {}
        o = overrides.get(p["id"])
        if o:
            if not str(o.get("note", "")).strip():
                sys.exit(f"build_lookup: override for {p['id']} has no public note")
            for f in OVERRIDABLE:
                if f in o and o[f] != rec[f]:
                    corrected[f] = [rec[f], o[f]]
                    rec[f] = o[f]
        case, _ = assign_case(rec)
        skip = bp.agency_skip(p)
        agencies = [a for a in (p.get("agency_authorizations") or []) if a and a not in skip]
        kind, name = bp.classify_assessor(p.get("independent_assessor") or "")
        out.append({
            "id": p["id"],
            "p": (p.get("csp") or "").strip(),
            "n": (p.get("cso") or "").strip(),
            "pk": bp.provider_key(p.get("csp") or ""),
            "t": rec["cert_type"],
            "tl": track_label(rec["cert_type"]),
            "tk": "trad" if is_trad(rec["cert_type"]) else "20x",
            "s": rec["status"],
            "c": rec["cert_class"] if rec["cert_class"] != "Unknown" else "",
            "i": rec["impact_level"] if rec["impact_level"] != "Unknown" else "",
            "path": p.get("cert_path") or "",
            # Some 20x listings carry no cert_date; fall back to the first "Certified" event in the status log.
            "d": ((p.get("cert_date") or "")[:10] or bp.timeline(p, p.get("cert_type") == "Rev5")["first_cert"])
                 if str(rec["status"]).startswith("FedRAMP Certified") else "",
            "ag": agencies,
            "a": bp.assessor_label(name) if kind == "3pao" else name,
            "case": case,
            "cui": rules["cases"][case]["cuiD"][0] == "lev",
            # Fields taken from the frozen Nov 2 record (i = impact level, ag = agency ATOs), marked * on the page.
            **({"sp": p["partnering_agency"]} if is_trad(rec["cert_type"]) and isinstance(p.get("partnering_agency"), str)
               and p.get("partnering_agency") else {}),
            **({"pd": p["pmo_auth_date"]} if p.get("pmo_auth_date") else {}),
            **({"lg": [k for f, k in (("impact_level", "i"), ("agency_authorizations", "ag"),
                                      ("partnering_agency", "sp"), ("pmo_auth_date", "pd"))
                       if f in p["_legacy"] and not (f == "impact_level" and "impact_level" in corrected)]}
               if p.get("_legacy") else {}),
            # Impact level taken from FedRAMP's old marketplace feed: the last day the feed showed it.
            **({"lu": p["_level_until"]} if p.get("_level_until") and "impact_level" not in corrected else {}),
            **({"ov": {"fields": corrected, "note": o["note"]}} if o else {}),
            **({"dis": disclosures[p["id"]]} if p["id"] in disclosures else {}),
        })
    out.sort(key=lambda r: (not r["s"].startswith("FedRAMP Certified"), r["p"].lower(), r["n"].lower()))
    return out


_URL_TAIL = re.compile(r"\s+-\s+https?://\S+$")
_PROVIDED_BY = re.compile(r"^\s*provided\s+(?:and|&)\s+managed\s+by\s+([^,.]+)", re.I)


def add_flags(products: list[dict], listings: list[dict], snap: str) -> None:
    """Status date, entered date and data-quality flags for the table view."""
    from collections import Counter
    from datetime import date
    raw = {p["id"]: p for p in products}
    groups: dict = {}
    for r in listings:
        if r["pk"]:
            groups.setdefault((r["pk"], norm_name(r["n"])), []).append(r)
    today = date.fromisoformat(snap)
    for r in listings:
        p = raw[r["id"]]
        ev = sorted(e["date"][:10] for e in (p.get("event_log") or []) if e.get("date"))
        r["sd"] = (p.get("status_date") or "")[:10] or (ev[-1] if ev else "")
        r["en"] = ev[0] if ev else r["sd"]
        fl = []
        for o in groups.get((r["pk"], norm_name(r["n"])), []):
            if o is r:
                continue
            if (o["t"], o["s"], o["i"], o["c"]) == (r["t"], r["s"], r["i"], r["c"]):
                if "Listed more than once" not in fl:
                    fl.append("Listed more than once")
            else:
                fl.append(f"Also listed: {o['tl']}, {o['s']}" + (f" ({o['i']})" if o["i"] and o["i"] != r["i"] else ""))
        if r["tk"] == "trad" and r["s"] == "Initial Implementation" and not r["ag"]:
            fl.append("Labeled traditional, no sponsor")
        if (r["s"] not in ("Legacy FedRAMP Ready",) and not r["s"].startswith("FedRAMP Certified")
                and r["sd"] and (today - date.fromisoformat(r["sd"])).days > 730):
            fl.append(f"No status change since {r['sd'][:4]}")
        if fl:
            r["fl"] = fl


def norm_name(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower().replace("™", "").replace("®", "")).strip()


def add_services(products: list[dict], listings: list[dict], hosted_cfg: dict) -> list[dict]:
    """Attach marketplace service lists to their listings and split out hosted third-party products.

    A host's own components stay search aliases of the host listing. Every other service on a
    designated host is a hosted product: it gets its own search result and card, decided by the
    rules' 'hosted' case, never by the host's verdicts.
    """
    hosts = hosted_cfg.get("hosts", {})
    by_id = {r["id"]: r for r in listings}
    for k in hosts:
        if k not in by_id:
            print(f"build_lookup: host {k} in hosted-services.json is not in this snapshot", file=sys.stderr)
    # Names a hosted product might also carry as a listing of its own.
    names: dict[str, str] = {}
    for r in listings:
        for n in (r["n"], r["p"]):
            names.setdefault(norm_name(n), r["id"])

    hosted = []
    for p in products:
        r = by_id[p["id"]]
        svcs = [s for s in (p.get("certified_services") or []) if (s.get("serviceName") or "").strip()]
        own, cfg = [], hosts.get(p["id"])
        for s in svcs:
            name = _URL_TAIL.sub("", s["serviceName"].strip())
            if not cfg or any(name.startswith(pre) for pre in cfg.get("own_prefix", [])):
                own.append(name)
                continue
            desc = (s.get("serviceDescription") or "").strip()
            m = _PROVIDED_BY.match(desc)
            hid = f"{p['id']}~{re.sub(r'[^A-Za-z0-9]+', '-', name).strip('-')[:48]}"
            hosted.append({
                "id": hid,
                "kind": "h",
                "p": m.group(1).strip() if m else "",
                "n": name,
                "pk": "",
                "t": "hosted",
                "tl": "Hosted product",
                "tk": "hosted",
                "s": "Hosted service",
                "host": p["id"],
                "since": (s.get("dateAvailable") or "")[:10],
                "own": names.get(norm_name(name), ""),
                "case": "hosted",
                "cui": False,
            })
        if own:
            r["sv"] = own
        hp = [h["id"] for h in hosted if h["host"] == p["id"]]
        if hp:
            r["hp"] = hp
    hosted.sort(key=lambda h: h["n"].lower())
    return hosted


# --------------------------------------------------------------------------
# Page
# --------------------------------------------------------------------------

PAGE = r"""<!DOCTYPE html>
<!-- generated by scripts/fedramp/build_lookup.py from %%SNAPNAME%% (%%DIGEST%%). Do not edit by hand. -->
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>FedRAMP Marketplace usability lookup | Archstone Security</title>
<meta name="description" content="What every FedRAMP Marketplace listing can actually be used for: federal data by impact level and CUI, by published rule. %%N%% listings, updated %%SNAPHUMAN%%.">
<link rel="canonical" href="%%SITE%%%%PATH%%">
<meta property="og:type" content="website">
<meta property="og:site_name" content="Archstone Security">
<meta property="og:title" content="What can this FedRAMP listing be used for?">
<meta property="og:description" content="Federal data by impact level and CUI, for every marketplace listing, by published rule. Updated %%SNAPHUMAN%%.">
<meta property="og:url" content="%%SITE%%%%PATH%%">
<meta property="og:image" content="%%SITE%%%%PATH%%og.png?v=1">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="What can this FedRAMP listing be used for? Federal data by impact level, CUI and DoD data, for every marketplace listing.">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:image" content="%%SITE%%%%PATH%%og.png?v=1">
<meta name="data-snapshot" content="%%SNAP%%">
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" sizes="96x96" href="/favicon/favicon-96x96.png">
<link rel="apple-touch-icon" href="/favicon/apple-touch-icon.png">
<link rel="preload" href="/font/IBMPlexSans-Regular.woff2" as="font" type="font/woff2" crossorigin>
<link rel="preload" href="/font/IBMPlexSans-SemiBold.woff2" as="font" type="font/woff2" crossorigin>
<link rel="preload" href="/font/IBMPlexMono-Medium.woff2" as="font" type="font/woff2" crossorigin>
<link rel="preload" href="listings.json?v=%%SNAP%%" as="fetch" crossorigin>
<link rel="stylesheet" href="/css/tokens.css">
<style>
%%NAVCSS%%
.wrap{max-width:1240px;margin:0 auto;padding:var(--s-6) max(20px,env(safe-area-inset-right,0px)) var(--s-7) max(20px,env(safe-area-inset-left,0px))}
.eyebrow{margin:0 0 var(--s-3)}
h1{margin:0;max-width:24ch}
.lede{font-size:var(--t-lede);color:var(--ink-soft);margin:var(--s-4) 0 0}
.pmo{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:var(--s-3);margin:var(--s-5) 0 0}
@media (max-width:760px){.pmo{grid-template-columns:1fr}}
.pmo blockquote{margin:0;background:var(--surface);border:1px solid var(--rule);border-left:0;border-radius:10px;padding:var(--s-3) var(--s-4)}
.pmo p{margin:0;font-weight:600;max-width:none}
.pmo cite{display:block;margin-top:var(--s-2);font:500 var(--t-micro)/1.4 var(--mono);letter-spacing:.06em;color:var(--ink-soft);font-style:normal}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}

.lk{display:grid;grid-template-columns:minmax(300px,400px) minmax(0,1fr);gap:var(--s-4);margin-top:var(--s-5);align-items:start}
.lk-list{background:var(--surface);border:1px solid var(--rule);border-radius:10px;display:flex;flex-direction:column;position:sticky;top:12px;max-height:calc(100vh - 24px)}
.lk-tools{padding:var(--s-3);border-bottom:1px solid var(--rule);display:grid;gap:var(--s-2)}
.lk-tools{background:var(--accent-fill);border-radius:10px 10px 0 0}
.lk-q{position:relative}
.lk-q svg{position:absolute;left:14px;top:50%;width:20px;height:20px;transform:translateY(-50%);color:var(--accent);pointer-events:none}
.lk-q kbd{position:absolute;right:12px;top:50%;transform:translateY(-50%);font:500 var(--t-micro)/1 var(--mono);color:var(--ink-soft);border:1px solid var(--rule-strong);border-radius:4px;padding:3px 6px;background:var(--surface);pointer-events:none}
.lk-q input:focus~kbd,.lk-q input:not(:placeholder-shown)~kbd{display:none}
@media (pointer:coarse){.lk-q kbd{display:none}.lk-tools input[type=search]{padding-right:14px}}
.lk-tools input[type=search]{width:100%;font:inherit;font-size:18px;font-weight:600;padding:14px 44px 14px 44px;border:2px solid var(--accent);border-radius:10px;background:var(--paper);color:var(--ink);box-shadow:0 1px 2px rgba(0,0,0,.06)}
.lk-tools input[type=search]::placeholder{font-weight:400;color:var(--ink-soft)}
.lk-tools input[type=search]:focus{outline:none;box-shadow:0 0 0 4px color-mix(in srgb,var(--accent) 25%,transparent)}
.lk-qlab{margin:0;font:600 var(--t-micro)/1.4 var(--mono);letter-spacing:.08em;text-transform:uppercase;color:var(--accent)}
.lk-f{display:flex;flex-wrap:wrap;gap:var(--s-2)}
.lk-f select{font:inherit;font-size:var(--t-small);padding:8px 10px;border:1px solid var(--rule-strong);border-radius:8px;background:var(--surface);color:var(--ink);min-height:40px;flex:1 1 130px}
.lk-f label.ck{display:flex;align-items:center;gap:8px;font-size:var(--t-small);min-height:40px;padding:0 4px;cursor:pointer;flex:1 1 100%}
.lk-f label.ck input{width:18px;height:18px;margin:0}
.lk-count{margin:0;font:500 var(--t-micro)/1.4 var(--mono);letter-spacing:.06em;color:var(--ink-soft)}
.lk-items{list-style:none;margin:0;padding:0;overflow-y:auto;flex:1 1 auto;min-height:200px}
.lk-items li+li{border-top:1px solid var(--rule)}
.lk-it{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:2px var(--s-2);width:100%;text-align:left;font:inherit;color:var(--ink);background:none;border:0;padding:12px var(--s-3);cursor:pointer;min-height:44px}
.lk-it:hover{background:var(--referent-fill)}
.lk-it[aria-current="true"]{background:var(--ink);color:#fff}
.lk-it[aria-current="true"] .mt{color:#D5DEE5}
.lk-it .pv{font-weight:600;font-size:var(--t-body);min-width:0;overflow-wrap:anywhere}
.lk-it .pr{grid-column:1/-1;font-size:var(--t-small);overflow-wrap:anywhere}
.lk-it .mt{grid-column:1/-1;font:var(--t-micro)/1.4 var(--mono);color:var(--ink-soft)}
.lk-it .cuitag{align-self:start;font:500 var(--t-micro)/1 var(--mono);padding:4px 6px;border-radius:5px;border:1px solid var(--referent);color:var(--referent);background:var(--referent-fill);white-space:nowrap}
.lk-it[aria-current="true"] .cuitag{border-color:#fff;color:#fff;background:transparent}
.lk-it .htag{align-self:start;font:500 var(--t-micro)/1 var(--mono);padding:4px 6px;border-radius:5px;border:1px dashed var(--gap);color:var(--gap);background:var(--gap-fill);white-space:nowrap}
.lk-it[aria-current="true"] .htag{border-color:#fff;color:#fff;background:transparent}
.lk-none{padding:var(--s-4) var(--s-3);color:var(--ink-soft);font-size:var(--t-small)}

.lk-panel{background:var(--surface);border:1px solid var(--rule);border-radius:12px;padding:var(--s-4);position:sticky;top:12px;max-height:calc(100vh - 24px);overflow-y:auto;min-width:0}
.lk-panel:focus{outline:none}
.lk-empty h2{margin:0 0 var(--s-2)}
.lk-empty p{color:var(--ink-soft);margin:0 0 var(--s-3)}
.back{display:none;align-items:center;gap:6px;font:inherit;font-weight:600;color:var(--referent);background:none;border:0;padding:8px 0;margin:0 0 var(--s-2);cursor:pointer;min-height:44px}
.cd-hd{display:flex;flex-wrap:wrap;justify-content:space-between;gap:var(--s-2) var(--s-4);align-items:baseline}
.cd-hd h2{margin:0;font-size:26px;overflow-wrap:anywhere}
.cd-hd .by{margin:var(--s-1) 0 0;color:var(--ink-soft)}
.lg{color:inherit;text-decoration:none;font-weight:600;margin-left:1px;vertical-align:super;font-size:.75em;line-height:0}
.facts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:1px;background:var(--rule);border:1px solid var(--rule);border-radius:8px;overflow:hidden;margin:var(--s-4) 0 0}
@media (max-width:1100px){.facts{grid-template-columns:repeat(2,minmax(0,1fr))}}
.facts div{background:var(--paper);padding:10px 12px;min-width:0}
.facts dt{font:500 var(--t-micro)/1.4 var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--ink-soft)}
.facts dd{margin:3px 0 0;font-weight:600;overflow-wrap:anywhere}
.facts dd small{display:block;font-weight:400;font-size:var(--t-small);color:var(--ink-soft)}
.bn{margin:var(--s-3) 0 0;padding:12px 14px;border-radius:8px;font-size:var(--t-small);line-height:1.55;max-width:none;border:1px solid var(--rule-strong);background:var(--referent-fill)}
.bn p{margin:0;max-width:none}.bn p+p{margin-top:8px}
.bn.warn{border:2px solid var(--gap);background:var(--gap-fill);margin-top:var(--s-4)}
.bn.warn b{color:var(--gap)}
.lk-warn{padding:12px var(--s-3);font-size:var(--t-small);line-height:1.5;background:var(--gap-fill);border-bottom:2px solid var(--gap)}
.lk-warn b{color:var(--gap)}
.bn.mine{border:1px solid var(--accent);background:var(--accent-fill)}
.bn.mine b{color:var(--accent)}
.bn ul{margin:6px 0 0;padding:0;list-style:none;display:grid;gap:4px}
.facts .lnk{font:inherit;font-weight:600;color:var(--referent);background:none;border:0;padding:0;text-align:left;text-decoration:underline;text-underline-offset:2px;cursor:pointer}
.bn button{font:inherit;color:var(--referent);background:none;border:0;padding:4px 0;text-align:left;text-decoration:underline;text-underline-offset:2px;cursor:pointer;min-height:32px}
.ch{margin:var(--s-4) 0 0}
.ch .r{display:grid;grid-template-columns:minmax(0,1.1fr) 200px minmax(0,1.4fr);gap:var(--s-2) var(--s-4);align-items:center;padding:14px 0;border-bottom:1px solid var(--rule)}
.ch .r.gate{border-bottom:2px solid var(--ink)}

@media (max-width:1100px){.ch .r{grid-template-columns:minmax(0,1fr) auto}.ch .r .nt{grid-column:1/-1}}
.ch .q{margin:0;font-weight:600;max-width:none}
.ch .ct{margin:3px 0 0;font:var(--t-micro)/1.4 var(--mono);color:var(--ink-soft);max-width:none}
.ch .nt{margin:0;font-size:var(--t-small);max-width:none}
.bd{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:999px;font-size:var(--t-small);font-weight:600;border-width:2px;white-space:nowrap}
.bd .ic{font-family:var(--mono);font-weight:500}
.bd.lev{border-style:solid;border-color:var(--referent);background:var(--referent);color:#fff}
.bd.dec{border-style:dashed;border-color:var(--partial);background:var(--partial-fill);color:var(--partial)}
.bd.no{border-style:solid;border-color:var(--gap);background:var(--gap-fill);color:var(--gap)}
.bd.wait{border-style:dotted;border-color:var(--manual);background:var(--surface);color:var(--manual)}
.legend{display:flex;flex-wrap:wrap;gap:var(--s-2) var(--s-3);margin:var(--s-3) 0 0}
.ags{margin:var(--s-4) 0 0}
.ags h3{margin:0 0 var(--s-2);font-size:var(--t-body)}
.ags ul{margin:0;padding-left:1.2em;columns:2 280px;column-gap:var(--s-5)}
.ags li{font-size:var(--t-small);margin:0 0 4px;break-inside:avoid}
.ags .ct{margin:var(--s-2) 0 0;font:var(--t-micro)/1.4 var(--mono);color:var(--ink-soft);max-width:none}
.hx{margin:var(--s-5) 0 0;padding-top:var(--s-3);border-top:1px solid var(--rule)}
.hx h3{margin:var(--s-4) 0 var(--s-2);font-size:var(--t-body)}
.hx h3:first-child{margin-top:0}
.hx .ct{margin:var(--s-1) 0 var(--s-2);font:var(--t-micro)/1.4 var(--mono);color:var(--ink-soft);max-width:none}
.hx table{width:100%;border-collapse:collapse;font-size:var(--t-small)}
.hx th,.hx td{text-align:left;vertical-align:top;padding:6px var(--s-2) 6px 0;border-bottom:1px solid var(--rule)}
.hx th{font-weight:600;color:var(--ink-soft);width:38%}
.hx td.v{word-break:break-word}
.hx .flag{margin:var(--s-2) 0;padding:var(--s-2) var(--s-3);border-left:3px solid currentColor;font-size:var(--t-small)}
.hx ol.tl{list-style:none;margin:0;padding:0}
.hx ol.tl li{display:grid;grid-template-columns:96px minmax(0,1fr);gap:var(--s-2);padding:5px 0;border-bottom:1px solid var(--rule);font-size:var(--t-small)}
.hx ol.tl li.st{font-weight:600}
.hx ol.tl .d{font-family:var(--mono);font-size:var(--t-micro);color:var(--ink-soft);padding-top:2px}
.hx .src{font-family:var(--mono);font-size:var(--t-micro);color:var(--ink-soft)}
.hx details{margin:var(--s-2) 0}
.hx summary{cursor:pointer;font-size:var(--t-small)}
.fn{margin:var(--s-4) 0 0;padding-top:var(--s-3);border-top:1px solid var(--rule);display:grid;gap:var(--s-2)}
.fn p{margin:0;font-size:var(--t-small);color:var(--ink-soft);max-width:none}
.fn b{color:var(--ink)}

@media (max-width:860px){
  .lk{grid-template-columns:1fr}
  .lk-list{position:static;max-height:none}
  .lk-items{max-height:70vh}
  .lk-panel{display:none}
  body.lk-open{overflow:hidden}
  body.lk-open .lk-panel{display:block;position:fixed;inset:0;z-index:100;border-radius:0;border:0;max-height:none;padding:var(--s-3) max(16px,env(safe-area-inset-right,0px)) var(--s-6) max(16px,env(safe-area-inset-left,0px))}
  .back{display:inline-flex}
  .lk-empty{display:none}
}
.lk-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:var(--s-2)}
.lk-view{display:inline-flex;border:1px solid var(--rule-strong);border-radius:8px;overflow:hidden}
.lk-view button{font:inherit;font-size:var(--t-small);padding:6px 14px;background:var(--surface);color:var(--ink);border:0;cursor:pointer;min-height:36px}
.lk-view button+button{border-left:1px solid var(--rule-strong)}
.lk-view button[aria-pressed="true"]{background:var(--ink);color:#fff}
body.lk-tbl .lk{grid-template-columns:minmax(0,1fr)}
.lk-list{min-width:0}
body.lk-tbl .lk-list{position:static;max-height:none}
body.lk-tbl .lk-tools{grid-template-columns:minmax(0,1fr)}
body.lk-tbl .lk-items{display:none}
body.lk-tbl .lk-panel,body.lk-tbl .lk-empty{display:none}
body.lk-tbl .back{display:inline-flex}
body.lk-tbl.lk-open{overflow:hidden}
body.lk-tbl.lk-open .lk-panel{display:block;position:fixed;top:0;right:0;bottom:0;width:min(820px,100%);z-index:100;border-radius:0;border:0;border-left:1px solid var(--rule);max-height:none;box-shadow:-12px 0 32px rgba(0,0,0,.14)}
.lk-scrim{display:none}
body.lk-tbl.lk-open .lk-scrim{display:block;position:fixed;inset:0;z-index:99;background:rgba(16,24,32,.32)}
.lk-tbl-wrap{overflow:auto;max-height:calc(100vh - 120px)}
.lk-tbl-wrap .lk-warn{margin:0}
.lk-t{width:100%;border-collapse:collapse;font-size:var(--t-small);min-width:1040px}
.lk-t th{position:sticky;top:0;z-index:1;background:var(--surface);text-align:left;padding:0;border-bottom:1px solid var(--rule-strong);vertical-align:bottom}
.lk-t th button{font:inherit;font-weight:600;color:var(--ink);background:none;border:0;padding:10px 12px;cursor:pointer;width:100%;text-align:inherit;white-space:nowrap}
.lk-t th.n{text-align:right}
.lk-t th .ar{display:inline-block;width:1em;margin-left:4px;color:var(--ink-soft);font-family:var(--mono)}
.lk-t th[aria-sort] .ar{color:var(--ink)}
.lk-t td{padding:9px 12px;border-bottom:1px solid var(--rule);vertical-align:top;overflow-wrap:break-word}
.lk-t td:first-child{overflow-wrap:anywhere;min-width:16rem}
.lk-t td.tk{white-space:nowrap}
.lk-t tbody tr{cursor:pointer}
.lk-t tbody tr:hover td{background:var(--referent-fill)}
.lk-t tbody tr[aria-current="true"] td{background:var(--referent-fill);box-shadow:inset 0 1px 0 var(--referent),inset 0 -1px 0 var(--referent)}
.lk-t .nm{font:inherit;font-weight:600;color:var(--ink);background:none;border:0;padding:0;text-align:left;cursor:pointer;text-decoration:underline;text-decoration-color:var(--rule-strong);text-underline-offset:2px}
.lk-t .nm:hover{text-decoration-color:currentColor}
.lk-t .pv{display:block;color:var(--ink-soft)}
.lk-t td.n{text-align:right;font-variant-numeric:tabular-nums}
.lk-t td.n.zero{color:var(--gap);font-weight:600}
.lk-t .dt{font:var(--t-micro)/1.4 var(--mono);white-space:nowrap}
.lk-t .fl{display:block;font-size:var(--t-micro);line-height:1.4;color:var(--gap)}
.lk-t .fl.also{color:var(--ink-soft)}
.lk-t .fl+.fl{margin-top:3px}
.lk-t .cui{font:500 var(--t-micro)/1 var(--mono);color:var(--referent);white-space:nowrap}
footer{display:flex;flex-wrap:wrap;gap:var(--s-2) var(--s-4);margin-top:var(--s-6);padding-top:var(--s-3);border-top:1px solid var(--rule);font-size:var(--t-small);color:var(--ink-soft)}
</style>
</head>
<body>
%%NAV%%
<main class="wrap">
  <p class="eyebrow">FedRAMP Marketplace · usability lookup · snapshot %%SNAPHUMAN%%</p>
  <h1>What can this listing actually be used for?</h1>
  <p class="lede">Every listing on the FedRAMP Marketplace, checked against the published rules for federal data and CUI. Pick one to see what its authorization supports and what it doesn’t. Each answer cites the rule it comes from.</p>
  <div class="pmo">
    <blockquote><p>Certification Classes indicate the level of assurance provided, not the level of security or protection provided.</p><cite>FedRAMP CR26 · Certification Classes</cite></blockquote>
    <blockquote><p>Agencies should not treat Certification Classes as one-for-one replacements for Low, Moderate, or High impact levels.</p><cite>FedRAMP CR26 · Certification Classes</cite></blockquote>
  </div>

  <div class="lk">
    <section class="lk-list" aria-label="Marketplace listings">
      <div class="lk-tools">
        <label class="lk-qlab" for="lk-q">Search any listing, including delisted ones</label>
        <div class="lk-q">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5 21 21"/></svg>
          <input id="lk-q" type="search" placeholder="Product, provider, FR ID…" autocomplete="off" spellcheck="false">
          <kbd aria-hidden="true">/</kbd>
        </div>
        <div class="lk-f">
          <label class="sr" for="lk-track">Track</label>
          <select id="lk-track">
            <option value="">All tracks</option>
            <option value="Rev5">Traditional</option>
            <option value="20x">20x</option>
            <option value="20x Pilot">20x Pilot</option>
            <option value="hosted">Hosted products (no listing of their own)</option>
          </select>
          <label class="sr" for="lk-status">Status</label>
          <select id="lk-status">
            <option value="">Any status</option>
            <option value="cert">Certified</option>
            <option value="ip">In process</option>
            <option value="ii">Initial implementation</option>
            <option value="ready">Legacy FedRAMP Ready</option>
            <option value="off">Off the marketplace (history only)</option>
          </select>
          <label class="ck"><input id="lk-cui" type="checkbox"> Meets DFARS 7012 for CUI</label>
        </div>
        <div class="lk-bar">
          <p class="lk-count" id="lk-count" aria-live="polite">Loading %%N%% listings…</p>
          <div class="lk-view" role="group" aria-label="View">
            <button type="button" data-view="list" aria-pressed="true">List</button><button type="button" data-view="table" aria-pressed="false">Table</button>
          </div>
        </div>
      </div>
      <ul class="lk-items" id="lk-items"></ul>
      <div class="lk-tbl-wrap" id="lk-tbl" hidden></div>
    </section>

    <section class="lk-panel" id="lk-panel" aria-label="Usability chart" tabindex="-1">
      <div class="lk-empty" id="lk-empty">
        <h2>Pick a listing</h2>
        <p>The chart answers six questions for the listing you choose. A ✓ means an agency can start from the package. It never replaces the agency’s own ATO.</p>
        <div class="legend" id="lk-legend"></div>
      </div>
      <div id="lk-card" hidden></div>
    </section>
  </div>
  <div class="lk-scrim" id="lk-scrim"></div>
  <noscript><p class="lede">This lookup needs JavaScript. The data behind it is at <a href="listings.json">listings.json</a>.</p></noscript>

  <p class="prov"><span>FedRAMP Marketplace export %%SNAPHUMAN%%</span><span>sha256 %%DIGEST%%</span><span>%%N%% listings</span><span>rules: data/fedramp/usability-rules.json</span></p>
  <footer>
    <span>Archstone Security</span>
    <span>Data as of %%SNAPHUMAN%%</span>
    <span><a href="%%MARKET%%">FedRAMP Marketplace</a></span>
    <span><a href="/fedramp-20x-adoption/">20x adoption, by the numbers</a></span>
    <span><a href="mailto:contact@archstonesecurity.com?subject=Marketplace%20lookup%20%E2%80%94%20correction">Corrections welcome</a></span>
  </footer>
</main>
%%NAVJS%%
<script>
(function () {
  var MARKET = '%%MARKET%%';
  var DATA = null, ALL = [], byId = {}, rowsEl = document.getElementById('lk-items');
  var q = document.getElementById('lk-q'), fTrack = document.getElementById('lk-track'),
      fStatus = document.getElementById('lk-status'), fCui = document.getElementById('lk-cui'),
      count = document.getElementById('lk-count'), panel = document.getElementById('lk-panel'),
      card = document.getElementById('lk-card'), empty = document.getElementById('lk-empty');
  var selected = null, lastBtn = null;
  var mobile = window.matchMedia('(max-width: 860px)');
  // "/" jumps to the search box from anywhere on the page, unless the reader is already typing somewhere.
  document.addEventListener('keydown', function (e) {
    if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
    var t = e.target, tag = t && t.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (t && t.isContentEditable)) return;
    e.preventDefault(); q.focus(); q.select();
  });
  var tbl = document.getElementById('lk-tbl'), scrim = document.getElementById('lk-scrim');
  var view = 'list', sortK = '', sortDir = 0;
  // Table columns. "first" is the direction a header's first click sorts in.
  var COLS = [
    { k: 'n', label: 'Product', v: function (r) { return r.n.toLowerCase(); } },
    { k: 'tl', label: 'Track', v: function (r) { return r.kind === 'h' ? 'Hosted' : r.tl; } },
    { k: 's', label: 'Status', v: function (r) { return r.kind === 'h' ? 'No listing of its own' : r.s; } },
    { k: 'sd', label: 'Status date', first: -1, v: function (r) { return r.sd || ''; } },
    { k: 'd', label: 'Authorized', first: -1, v: function (r) { return r.d || ''; } },
    { k: 'lv', label: 'Level', v: function (r) { return levelText(r); } },
    { k: 'ag', label: 'Agency ATOs', num: 1, first: -1, v: function (r) { return r.kind === 'h' ? '' : r.ag.length; } },
    { k: 'a', label: 'Assessor', v: function (r) { return r.kind === 'h' ? '' : (r.a || ''); } },
    { k: 'fl', label: 'Flags', first: -1, v: function (r) { return (r.fl || []).length || ''; } }
  ];

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function fmtDate(d) {
    if (!d) return '';
    var m = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    var p = d.split('-');
    return (+p[2]) + ' ' + m[+p[1] - 1] + ' ' + p[0];
  }
  function statusGroup(s) {
    if (s === 'Hosted service') return 'hosted';
    if (s === 'Not on the marketplace') return 'off';
    if (s.indexOf('FedRAMP Certified') === 0) return 'cert';
    if (s === 'Legacy FedRAMP Ready') return 'ready';
    if (s === 'Initial Implementation') return 'ii';
    return 'ip';
  }
  function shortStatus(s) {
    return { cert: 'Certified', ready: 'Legacy Ready', ii: 'Initial implementation', ip: 'In process', hosted: 'No listing of its own', off: 'Off the marketplace' }[statusGroup(s)];
  }
  function lg(r, k) {
    if (k === 'i' && r.lu) {
      var t = 'From FedRAMP\u2019s old marketplace feed, last shown ' + esc(fmtDate(r.lu));
      return '<a class="lg" href="#lk-lg" title="' + t + '" aria-label="' + t + '">*</a>';
    }
    return r.lg && r.lg.indexOf(k) >= 0 && DATA.legacy
      ? '<a class="lg" href="#lk-lg" title="From the ' + esc(DATA.legacy.human) + ' export" aria-label="From the ' + esc(DATA.legacy.human) + ' export">*</a>' : '';
  }
  function levelText(r) {
    if (r.kind === 'h') return 'inside ' + byId[r.host].n;
    if (r.tk === 'trad') return r.i || r.c || 'Level not listed';
    return r.c || 'Class not assigned';
  }
  function fill(t, r) {
    var h = r.kind === 'h' ? byId[r.host] : null;
    return t.split('{status}').join(r.s).split('{host}').join(h ? h.n : '')
      .split('{hostProvider}').join(h ? h.p.replace(/\.$/, '') : '').split('{hostId}').join(h ? h.id : '')
      .split('{service}').join(r.n);
  }
  function hasTerm(hay, t) { return /\d/.test(t) ? hay.indexOf(t) >= 0 : hay.indexOf(' ' + t) >= 0; }
  function badge(state) {
    var s = DATA.rules.states[state];
    return '<span class="bd ' + state + '"><span class="ic" aria-hidden="true">' + esc(s.icon) + '</span>' + esc(s.label) + '</span>';
  }

  function matches(r, terms) {
    if (fTrack.value && r.t !== fTrack.value) return false;
    if (fStatus.value && statusGroup(r.s) !== fStatus.value) return false;
    if (fCui.checked && !r.cui) return false;
    // Words match from their start ("vanta" finds Vanta, not Advantage); anything with a digit
    // matches anywhere, so a partial FR ID still finds its listing.
    for (var i = 0; i < terms.length; i++) if (!hasTerm(r._hay, terms[i])) return false;
    return true;
  }

  function renderList() {
    var terms = q.value.toLowerCase().split(/\s+/).filter(Boolean);
    var shown = ALL.filter(function (r) { return matches(r, terms); });
    var html = shown.map(function (r) {
      var cur = selected && selected.id === r.id ? 'true' : 'false';
      if (r.kind === 'h') {
        var h = byId[r.host];
        return '<li><button type="button" class="lk-it" data-id="' + esc(r.id) + '" aria-current="' + cur + '">' +
          '<span class="pv">' + esc(r.n) + '</span><span class="htag" title="No FedRAMP listing of its own">Hosted</span>' +
          '<span class="pr">' + (r.p ? 'by ' + esc(r.p) : 'Vendor not stated') + '</span>' +
          '<span class="mt">Hosted product · inside ' + esc(h.n) + ' (' + esc(h.p.replace(/\.$/, '')) + ')</span></button></li>';
      }
      // Say why a listing matched when the hit was one of its listed services, not its name.
      var via = '';
      if (terms.length && r.sv && !terms.every(function (t) { return hasTerm(r._base, t); })) {
        var hit = r.sv.filter(function (n) { var hay = ' ' + n.toLowerCase().replace(/[^a-z0-9]+/g, ' '); return terms.some(function (t) { return hasTerm(hay, t); }); });
        if (hit.length) via = '<span class="mt">Listed service: ' + esc(hit.slice(0, 2).join('; ')) + '</span>';
      }
      return '<li><button type="button" class="lk-it" data-id="' + esc(r.id) + '" aria-current="' + cur + '">' +
        '<span class="pv">' + esc(r.p) + '</span>' +
        (r.cui ? '<span class="cuitag" title="Meets DFARS 7012 for CUI">7012 ✓</span>' : '<span></span>') +
        '<span class="pr">' + esc(r.n) + '</span>' +
        '<span class="mt">' + esc(r.tl) + ' · ' + esc(levelText(r)) + ' · ' + esc(shortStatus(r.s)) + '</span>' + via +
        '</button></li>';
    }).join('');
    var idHosts = terms.length === 1 && /^[a-z]*\d{6,}[a-z]*$/.test(terms[0])
      ? DATA.listings.filter(function (r) { return r.hp && r.id.toLowerCase().indexOf(terms[0]) >= 0; }) : [];
    var notice = idHosts.map(function (h) {
      return '<li class="lk-warn"><b>' + esc(h.id) + ' is ' + esc(h.n) + ' (' + esc(h.p.replace(/\.$/, '')) + ').</b> ' +
        h.hp.length + ' other vendors’ products are listed inside it with no FedRAMP listing of their own. ' +
        'If a vendor gave you this ID for their product, it is the host’s ID; find the product below.</li>';
    }).join('');
    if (view === 'table') renderTable(shown, notice);
    else rowsEl.innerHTML = notice + (html || '<li class="lk-none">No listings match. Try fewer words or clear a filter.</li>');
    var nl = DATA.listings.length, nh = DATA.hosted.length;
    count.textContent = shown.length === ALL.length
      ? nl + ' listings · ' + nh + ' hosted products'
      : shown.length + ' of ' + ALL.length + ' results';
  }

  function renderTable(shown, notice) {
    var col = COLS.filter(function (c) { return c.k === sortK; })[0];
    var rows = shown.slice();
    if (col && sortDir) {
      var idx = new Map(shown.map(function (r, i) { return [r, i]; }));
      rows.sort(function (x, y) {
        var a = col.v(x), b = col.v(y);
        if (a === '' || b === '') return a === b ? idx.get(x) - idx.get(y) : (a === '' ? 1 : -1);
        if (typeof a === 'string') { var c = a.localeCompare(b); if (c) return c * sortDir; }
        else if (a !== b) return (a < b ? -1 : 1) * sortDir;
        return idx.get(x) - idx.get(y);
      });
    }
    var head = '<thead><tr>' + COLS.map(function (c) {
      var on = c.k === sortK && sortDir;
      return '<th' + (c.num ? ' class="n"' : '') + (on ? ' aria-sort="' + (sortDir > 0 ? 'ascending' : 'descending') + '"' : '') + '>' +
        '<button type="button" data-sort="' + c.k + '">' + esc(c.label) + '<span class="ar" aria-hidden="true">' + (on ? (sortDir > 0 ? '▲' : '▼') : '↕') + '</span></button></th>';
    }).join('') + '</tr></thead>';
    var body = rows.map(function (r) {
      var cur = selected && selected.id === r.id ? 'true' : 'false';
      var h = r.kind === 'h' ? byId[r.host] : null;
      var ag = h ? '—' : String(r.ag.length) + lg(r, 'ag');
      var flags = (r.fl || []).map(function (f) {
        return '<span class="fl' + (f.indexOf('Also listed') === 0 ? ' also' : '') + '">' + esc(f) + '</span>';
      }).join('');
      return '<tr data-id="' + esc(r.id) + '" aria-current="' + cur + '">' +
        '<td><button type="button" class="nm" data-id="' + esc(r.id) + '">' + esc(r.n) + '</button>' +
        '<span class="pv">' + esc(h ? (r.p ? 'by ' + r.p + ' · ' : '') + 'inside ' + h.n : r.p) + '</span>' +
        (r.cui ? '<span class="cui" title="Meets DFARS 7012 for CUI">7012 ✓</span>' : '') + '</td>' +
        '<td class="tk">' + esc(h ? 'Hosted' : r.tl) + '</td>' +
        '<td>' + esc(h ? 'No listing of its own' : r.s) + '</td>' +
        '<td class="dt">' + esc(r.sd || '—') + '</td>' +
        '<td class="dt">' + esc(r.d || '—') + '</td>' +
        '<td>' + esc(levelText(r)) + '</td>' +
        '<td class="n' + (!h && r.tk === '20x' && r.s.indexOf('FedRAMP Certified') === 0 && !r.ag.length ? ' zero' : '') + '">' + ag + '</td>' +
        '<td>' + esc(h ? '—' : (r.a || '—')) + '</td>' +
        '<td>' + (flags || '') + '</td></tr>';
    }).join('');
    tbl.innerHTML = (notice ? '<div class="lk-warn">' + notice.replace(/^<li class="lk-warn">|<\/li>$/g, '') + '</div>' : '') +
      (rows.length ? '<table class="lk-t">' + head + '<tbody>' + body + '</tbody></table>'
                   : '<p class="lk-none">No listings match. Try fewer words or clear a filter.</p>');
  }

  function setUrl(id) {
    var u = new URLSearchParams();
    if (view === 'table') u.set('view', 'table');
    if (q.value) u.set('q', q.value);
    if (id) u.set('id', id);
    var qs = u.toString();
    try { history.replaceState(null, '', qs ? '?' + qs : location.pathname); } catch (e) {}
  }

  function setView(v, quiet) {
    view = v === 'table' ? 'table' : 'list';
    document.body.classList.toggle('lk-tbl', view === 'table');
    if (view === 'list' && !mobile.matches) document.body.classList.remove('lk-open');
    Array.prototype.forEach.call(document.querySelectorAll('.lk-view button'), function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-view') === view ? 'true' : 'false');
    });
    rowsEl.hidden = view === 'table';
    tbl.hidden = view !== 'table';
    try { localStorage.setItem('lk-view', view); } catch (e) {}
    if (DATA) renderList();
    if (view === 'list' && selected && !mobile.matches) select(selected.id, { quiet: true });
    if (!quiet) setUrl(view === 'list' && selected ? selected.id : null);
  }

  function banners(r) {
    var b = [];
    if (r.ov) {
      var bits = Object.keys(r.ov.fields).map(function (f) {
        var v = r.ov.fields[f];
        return esc(f.replace('cert_', '').replace('_', ' ')) + ' “' + esc(v[0] || 'blank') + '” → “' + esc(v[1]) + '”';
      });
      b.push('<p class="bn mine"><b>Corrected by Archstone.</b> ' + (bits.length ? 'Marketplace ' + bits.join('; ') + '. ' : '') + esc(r.ov.note) + '</p>');
    }
    if (r.dis) b.push('<p class="bn mine"><b>Disclosure.</b> ' + esc(r.dis) + '</p>');
    var certified = statusGroup(r.s) === 'cert';
    if (r.tk === 'trad' && certified && r.c && r.i) {
      b.push('<p class="bn"><b>Same label, different meaning.</b> The marketplace now labels traditional listings with a class too. Here “' +
        esc(r.c) + '” stands for a traditional ' + esc(r.i) + ' authorization. A 20x listing labeled “' + esc(r.c) +
        '” carries the same words and different standing, including for CUI. The track decides; the class label doesn’t.</p>');
    }
    if (r.t === '20x Pilot' && r.c) {
      var pb = DATA.rules.pilotBanner.split('{class}').join(r.c).split('{date}').join(fmtDate(r.d) || 'an unlisted date');
      b.push('<p class="bn"><b>' + esc(pb).replace(/^([^.]*\.)/, '$1</b>') + '</p>');
    }
    if (r.tk === '20x' && r.c === 'Class A') {
      b.push('<p class="bn"><b>' + esc(DATA.rules.classABanner).replace(/^([^.]*\.)/, '$1</b>') + '</p>');
    }
    if (r.tk === '20x' && r.i) {
      b.push('<p class="bn"><b>Impact label ignored.</b> The marketplace lists this 20x listing at “' + esc(r.i) +
        '” impact. A 20x class is not an impact-level authorization, and FedRAMP says not to treat classes as replacements for impact levels, so the chart doesn’t use that field.</p>');
    }
    if (r.kind === 'h') {
      b.push('<div class="bn mine">' + fill(DATA.rules.hostedBanner, r).split('\n\n').map(function (para) {
        return '<p>' + esc(para).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>') + '</p>';
      }).join('') + '</div>');
      if (r.own) b.push('<p class="bn"><b>This product also has a listing of its own.</b> <button type="button" data-go="' + esc(r.own) + '">' + esc(byId[r.own].n) + '</button> — check that listing’s card instead.</p>');
      return b.join('');
    }
    var sib = DATA.listings.filter(function (o) { return o.pk === r.pk && o.id !== r.id && r.pk; });
    if (sib.length) {
      b.push('<div class="bn"><b>Other listings from ' + esc(r.p.replace(/\.$/, '')) + '.</b> Check these too; an uplift or a second track appears as a separate listing.<ul>' +
        sib.map(function (o) {
          return '<li><button type="button" data-go="' + esc(o.id) + '">' + esc(o.n) + '</button> <span class="ct">' +
            esc(o.tl) + ' · ' + esc(levelText(o)) + ' · ' + esc(shortStatus(o.s)) + '</span></li>';
        }).join('') + '</ul></div>');
    }
    return b.join('');
  }

  // Vendors hosted inside a platform's boundary hand out the platform's FR ID as their own.
  // Anyone landing on such an ID, by search or deep link, sees that before any tick.
  function hostWarning(r) {
    if (!r.hp) return '';
    var hb = DATA.rules.hostBanner.split('{host}').join(r.n).split('{hostId}').join(r.id);
    return '<div class="bn warn" role="note"><b>' + esc(hb).replace(/^([^?]*\?)/, '$1</b>') + '<ul>' +
      r.hp.map(function (id) {
        var o = byId[id];
        return '<li><button type="button" data-go="' + esc(o.id) + '">' + esc(o.n) + '</button>' + (o.p ? ' <span class="ct">by ' + esc(o.p) + '</span>' : '') + ' <span class="ct">✕ not covered</span></li>';
      }).join('') + '</ul></div>';
  }

  function renderCard(r) {
    var rules = DATA.rules, cs = rules.cases[r.case];
    var gateWait = cs.gate[0] === 'wait';
    var h = r.kind === 'h' ? byId[r.host] : null;
    var facts = h ? [
      ['Track', 'Hosted product<small>no FedRAMP listing of its own</small>'],
      ['Provided by', esc(r.p || 'Not stated in the listing')],
      ['Listed inside', '<button type="button" class="lnk" data-go="' + esc(h.id) + '">' + esc(h.n) + '</button><small>' + esc(h.p) + '</small>'],
      ['Host authorization', esc(h.tl) + ' · ' + esc(levelText(h)) + '<small>' + esc(h.s) + '</small>'],
      ['Listed since', esc(fmtDate(r.since) || 'Not stated')],
      ['Own listing', r.own ? '<button type="button" class="lnk" data-go="' + esc(r.own) + '">' + esc(byId[r.own].id) + '</button>' : 'None'],
      ['Host assessor', esc(h.a || 'None listed')],
      ['Host marketplace ID', '<a href="' + MARKET + encodeURIComponent(h.id) + '/" rel="noopener">' + esc(h.id) + '</a>']
    ] : [
      ['Track', esc(r.tl)],
      [r.tk === 'trad' ? 'Impact level' : 'Class', esc(levelText(r)) + (r.tk === 'trad' ? lg(r, 'i') : '') + (r.tk === 'trad' && r.c ? '<small>labeled ' + esc(r.c) + '</small>' : '')],
      ['Status', esc(r.s || '—')],
      ['Certified', esc(fmtDate(r.d) || '—') + (r.pd ? '<small>PMO authorization ' + esc(fmtDate(r.pd)) + lg(r, 'pd') + '</small>' : '')],
      ['Path', esc(r.path || '—') + (r.sp ? '<small>sponsor: ' + esc(r.sp) + lg(r, 'sp') + '</small>' : '')],
      ['Agency ATOs', r.ag.length ? r.ag.length + lg(r, 'ag') + '<small><a href="#lk-ag">listed below</a></small>' : '0'],
      ['Assessor', esc(r.a || 'None listed')],
      ['Marketplace ID', '<a href="' + MARKET + encodeURIComponent(r.id) + '/" rel="noopener">' + esc(r.id) + '</a>']
    ];
    var rows = rules.rows.map(function (row) {
      var c = cs[row.key], st = c[0], note = fill(c[1], r);
      var cls = 'r' + (row.key === 'gate' ? ' gate' : '') + (gateWait && row.key !== 'gate' ? ' dim' : '');
      return '<div class="' + cls + '" role="row">' +
        '<div role="rowheader"><p class="q">' + esc(row.q) + '</p><p class="ct">' + esc(row.cite[r.tk]) + '</p></div>' +
        '<div role="cell">' + badge(st) + '</div>' +
        '<p class="nt" role="cell">' + esc(note) + '</p></div>';
    }).join('');
    card.innerHTML =
      '<button type="button" class="back" data-back><span aria-hidden="true">←</span> All listings</button>' +
      '<div class="cd-hd"><div><p class="eyebrow">' + esc(h ? 'Hosted in ' + h.id : r.id) + '</p><h2 id="lk-h" tabindex="-1">' + esc(r.n) + '</h2><p class="by">' + esc(h ? (r.p ? r.p + ' · inside ' + h.n : 'inside ' + h.n) : r.p) + '</p></div></div>' +
      hostWarning(r) +
      '<dl class="facts">' + facts.map(function (f) { return '<div><dt>' + f[0] + '</dt><dd>' + f[1] + '</dd></div>'; }).join('') + '</dl>' +
      banners(r) +
      '<div class="ch" role="table" aria-label="What this listing supports">' + rows + '</div>' +
      (!h && r.ag.length ? '<section class="ags" id="lk-ag" aria-label="Agency authorizations"><h3>Agency ATOs (' + r.ag.length + ')' + lg(r, 'ag') + '</h3><ul>' +
        r.ag.map(function (i) { return DATA.agencies[i]; }).sort().map(function (a) { return '<li>' + esc(a) + '</li>'; }).join('') +
        '</ul><p class="ct">' + (lg(r, 'ag') ? (r.tk === 'trad' ? 'Agencies the marketplace listed as having authorized this offering in its ' + esc(DATA.legacy.human) + ' export, other than the FedRAMP PMO. The current export lists none.' : 'Agencies FedRAMP has recorded as authorizing this offering, other than the FedRAMP PMO, including ATOs its current export no longer shows. The history below says which.') : 'Agencies the marketplace lists as having authorized this offering, other than the FedRAMP PMO.') + '</p></section>' : '') +
      (h ? '' : '<section class="hx" id="lk-hx" aria-label="History and details"><p class="ct">Loading this listing\u2019s history\u2026</p></section>') +
      '<div class="fn">' +
        '<p><b>A ✓ is a starting point, not a permission.</b> For federal data and agency CUI, the agency still categorizes its own system, runs RMF and issues its own ATO. DFARS 7012 has no agency ATO step, so for DoD contractors the listing’s status is the bar itself.</p>' +
        (r.lg && r.lg.length && DATA.legacy ? '<p id="lk-lg"><b>* Kept from FedRAMP\u2019s earlier data.</b> ' +
          (r.lu ? 'The export has no impact level for this listing. The one shown is from FedRAMP\u2019s old marketplace feed, which last carried it on ' + esc(fmtDate(r.lu)) + ', and it agrees with the listing\u2019s class. Confirm it in the package. ' : '') +
          (r.lg.filter(function (k) { return k !== 'pd' && !(k === 'i' && r.lu); }).length ? (r.tk === 'trad'
            ? 'From November 3, 2026 the marketplace export stopped publishing impact levels and sponsors for traditional authorizations and dropped the agency ATO list from many of them, without notice. Where the current export has nothing, this listing keeps the value from the ' + esc(DATA.legacy.human) + ' export, the last complete one (<code>' + esc(DATA.legacy.file) + '</code>, SHA-256 <code>' + esc(DATA.legacy.sha256.slice(0, 12)) + '</code>). '
            : 'From November 3, 2026 the marketplace export stopped showing some agency ATOs on 20x listings, without notice. Agency ATOs marked * are ones FedRAMP recorded for this listing earlier (in its old marketplace feed or earlier exports) and no longer publishes; the history below gives the dates. ') : '') +
          (r.lg.indexOf('pd') >= 0 ? 'The PMO authorization date is the FedRAMP PMO\u2019s own authorization of this listing, which FedRAMP\u2019s ATO table recorded until it deleted the PMO\u2019s records on November 6, 2026.' : '') + '</p>' : '') +
        '<p>DoD Impact Levels (IL2–IL5) are a separate DISA authorization and aren’t covered here. Listings are shown as the marketplace lists them, as of ' + esc(DATA.snapshotHuman) + ', unless marked as corrected or with *.</p>' +
      '</div>';
    card.hidden = false;
    empty.hidden = true;
    if (!h) loadHistory(r);
  }


  var SRC = { export: 'marketplace export', old_feed: 'FedRAMP’s old feed', status_log: 'FedRAMP status changelog',
              table: 'FedRAMP ATO table', legacy: 'FedRAMP’s old feed', former_dependents: 'former Dependent Products list' };
  var FIELD = { csp: 'Provider', cso: 'Offering', status: 'Status', phase: 'Phase', cert_type: 'Track', cert_path: 'Path',
    cert_class: 'Class', impact_level: 'Impact level', independent_assessor: 'Assessor', partnering_agency: 'Sponsor',
    annual_assessment: 'Annual assessment', cert_date: 'Certified date', status_date: 'Status date', service_model: 'Service model',
    deployment_model: 'Deployment model', business_categories: 'Business categories', uei: 'UEI', small_business: 'Small business',
    under_cap: 'Under corrective action', fedramp_msg: 'FedRAMP’s listing message', website: 'Website',
    trust_center: 'Trust center', independent_assessor_id: 'Assessor ID' };
  function val(v) {
    if (v === null || v === undefined || v === '') return '—';
    if (Array.isArray(v)) return v.map(function (x) { return typeof x === 'object' ? (x.serviceName || x.name || JSON.stringify(x)) : x; }).join(', ');
    if (typeof v === 'boolean') return v ? 'Yes' : 'No';
    if (typeof v === 'string' && /^\d{4}-\d{2}-\d{2}/.test(v)) return fmtDate(v.slice(0, 10)) || v;
    return String(v);
  }
  function link(id, label) {
    return byId[id] ? '<button type="button" class="lnk" data-go="' + esc(id) + '">' + esc(label || byId[id].n) + '</button>'
      : esc(label || id);
  }
  function loadHistory(r) {
    var box = document.getElementById('lk-hx');
    if (!box) return;
    fetch('l/' + encodeURIComponent(r.id.replace(/[^A-Za-z0-9_-]/g, '_')) + '.json?v=' + DATA.snapshot).then(function (res) {
      if (!res.ok) throw new Error(res.status);
      return res.json();
    }).then(function (x) {
      if (!selected || selected.id !== r.id) return;
      box.innerHTML = renderHistory(x);
    }).catch(function () {
      box.innerHTML = '<p class="ct">No history file for this listing yet.</p>';
    });
  }
  function authLabel(a) { return [a.track, a.class, a.impact].filter(Boolean).join(' · '); }
  function assessorTxt(v) {
    if (!v) return 'not shown';
    return /Federal Risk and Authorization Management Program/.test(v) ? 'FedRAMP PMO (no third-party assessor)' : v;
  }
  var FR_REPO = 'https://github.com/FedRAMP/marketplace-fedramp-gov-data/commit/';
  // Edits FedRAMP made to its own published records, newest first, one line per day, file and commit.
  function renderRecordChanges(evs) {
    var days = [], at = {};
    evs.forEach(function (e) {
      var k = e.date + e.src + e.commit;
      if (!at[k]) { at[k] = { date: e.date, src: e.src, commit: e.commit, t: [] }; days.push(at[k]); }
      var day = function (d) { return fmtDate(d) || d; }, f = (FIELD['cert_' + e.field] || e.field || '').toLowerCase();
      if (e.what === 'first') {
        at[k].t.push('first published: ' + [e.status, e.track || 'no track shown', e.path && e.path + ' path', e['class']].filter(Boolean).join(', '));
      } else if (e.what === 'removed') at[k].t.push('entry removed: ' + e.status + ', ' + day(e.on));
      else if (e.what === 'backdated') at[k].t.push('entry added for an earlier date: ' + e.status + ', ' + day(e.on));
      else if (e.field === 'date') at[k].t.push(e.status + ' date changed: ' + day(e.from) + ' → ' + day(e.to));
      else if (e.field === 'status') at[k].t.push('entry for ' + day(e.on) + ' changed: ' + e.from + ' → ' + e.to);
      else at[k].t.push(f + (!e.from ? ' added: ' + e.to : !e.to ? ' removed: ' + e.from : ' changed: ' + e.from + ' → ' + e.to));
    });
    var html = '<p class="ct">Edits FedRAMP made to what it had already published about this listing, newest first. Its status changelog is ' +
      'edited in place and shows only the current values, so these come from the dated versions in FedRAMP’s public repository, from July 17, 2026. ' +
      'Bulk renames of status names are left out.</p><ol class="tl">' +
      days.reverse().map(function (d) {
        return '<li><span class="d">' + esc(fmtDate(d.date) || d.date) + '</span><span>' + (d.src === 'pkg' ? 'Package file' : 'Status changelog') + ' ' +
          esc(d.t.join('; ')) + ' <a class="src" href="' + FR_REPO + esc(d.commit) + '" rel="noopener" target="_blank">FedRAMP commit ' + esc(d.commit.slice(0, 7)) + '</a></span></li>';
      }).join('') + '</ol>';
    // A listing whose only edits are fields being filled in gets the list folded away.
    var changed = evs.some(function (e) { return e.what === 'removed' || e.what === 'backdated' || (e.what === 'edit' && e.from); });
    return changed ? '<h3>How FedRAMP’s records changed</h3>' + html
      : '<details><summary>How FedRAMP’s records changed: fields added only</summary>' + html + '</details>';
  }
  function renderHistory(x) {
    var out = [];
    var cur = x.current;
    if (x.conflict) {
      out.push('<p class="flag">FedRAMP’s published records disagree on this listing’s track: its package file says ' + esc(x.conflict['package']) +
        ', and the marketplace says ' + esc(x.conflict.marketplace) + '. This page follows the marketplace.</p>');
    }
    var au = x.authorizations || [];
    if (au.length > 1) {
      var last = au.length - 1;
      out.push('<h3>Authorizations on this listing: ' + au.length + '</h3><p class="ct">FedRAMP’s export shows only the latest. ' +
        'Earlier ones come from FedRAMP’s status changelog and old feed. A certification that changes the track or class counts as a new authorization; a recertification on the same footing does not.</p><table>' +
        au.map(function (a, i) {
          var ag = (x.atos || []).filter(function (t) { return !t.pmo && t.under === i; }).map(function (t) { return t.agency; });
          return '<tr><th>' + esc(fmtDate(a.date) || a.date) + (i === last ? ' <span class="src">current</span>' : '') + '</th><td class="v">' +
            esc(authLabel(a) || '—') + (i === last && (a.impact_source === 'old_feed' || a.assessor_source === 'old_feed') ? '<sup class="lg">*</sup>' : '') +
            '<br><span class="src">Assessor: ' + esc(assessorTxt(a.assessor)) +
            (a.until ? ' · superseded ' + esc(fmtDate(a.until) || a.until) : '') + '</span>' +
            (ag.length ? '<br>Agency ATOs dated under it: ' + esc(ag.join(', ')) : '') + '</td></tr>';
        }).reverse().join('') + '</table>');
      var early = (x.atos || []).filter(function (t) { return !t.pmo && typeof t.under === 'number' && t.under < last; }).length;
      if (early) out.push('<p class="flag">' + early + ' agency ATO' + (early === 1 ? ' is' : 's are') + ' dated before the current authorization (' +
        esc(authLabel(au[last])) + '). FedRAMP’s data doesn’t say whether ' + (early === 1 ? 'that agency' : 'those agencies') + ' reviewed the newer package.</p>');
    }
    if (cur) {
      var keys = ['status', 'phase', 'cert_type', 'cert_path', 'cert_class', 'cert_date', 'status_date', 'independent_assessor',
                  'service_model', 'deployment_model', 'business_categories', 'uei', 'small_business', 'under_cap', 'website', 'trust_center'];
      out.push('<h3>As FedRAMP reports it today</h3><p class="ct">Marketplace export of ' + esc(DATA.snapshotHuman) + '. Empty fields are left out.</p><table>' +
        keys.filter(function (k) { var v = cur[k]; return !(v === null || v === undefined || v === '' || v === 'Unknown' || (Array.isArray(v) && !v.length)); })
          .map(function (k) { return '<tr><th>' + esc(FIELD[k] || k) + '</th><td class="v">' + esc(val(cur[k])) + '</td></tr>'; }).join('') + '</table>');
    } else {
      out.push('<h3>Not on the marketplace</h3><p class="ct">This listing is not in today’s marketplace export. What FedRAMP last published about it is below.</p>');
    }
    var kept = Object.keys(x.kept || {});
    if (kept.length) {
      out.push('<h3>Kept from earlier FedRAMP data<sup class="lg">*</sup></h3><p class="ct">' +
        (cur ? 'Fields today’s export leaves empty. ' : '') + 'Each value is the last one FedRAMP published, with the source and the last date it was shown.</p><table>' +
        kept.map(function (k) { var v = x.kept[k];
          return '<tr><th>' + esc(v.label || FIELD[k] || k) + '<sup class="lg">*</sup></th><td class="v">' + esc(val(v.value)) +
            ' <span class="src">' + esc(SRC[v.source] || v.source) + ', until ' + esc(fmtDate(v.shown_until) || v.shown_until) + '</span></td></tr>'; }).join('') + '</table>');
    }
    var rel = x.relationships;
    if (rel) {
      (rel.flags || []).forEach(function (f) { out.push('<p class="flag">' + esc(f.text) + '</p>'); });
      var on = (rel.built_on || []).filter(function (b) { return b.certified; });
      var unc = (rel.built_on || []).filter(function (b) { return !b.certified; });
      if (on.length || unc.length) {
        out.push('<h3>Built on</h3><p class="ct">What this listing declares inside its minimum assessment scope. Using a certified platform does not put this product inside that platform’s authorization.</p><table>' +
          on.map(function (b) {
            return '<tr><th>' + (b.id ? link(b.id, byId[b.id] ? null : (b.as_declared || b.id)) : esc(b.as_declared)) + '</th><td class="v">' +
              (b.source === 'former_dependents' ? '<span class="src">from that listing’s former Dependent Products list</span>' : esc(b.use || '')) +
              (b.id && !byId[b.id] ? ' <span class="src">not on the marketplace</span>' : '') + '</td></tr>'; }).join('') +
          unc.map(function (b) { return '<tr><th>' + esc(b.as_declared) + '</th><td class="v"><span class="src">not FedRAMP Certified' + (b.provider ? ', ' + esc(b.provider) : '') + '</span> ' + esc(b.use || '') + '</td></tr>'; }).join('') +
          '</table>');
      }
      var used = rel.used_by || [];
      if (used.length) {
        out.push('<details><summary><b>Used by ' + used.length + ' other listing' + (used.length === 1 ? '' : 's') + '</b></summary><ul class="ags">' +
          used.map(function (u) { return '<li>' + link(u.id) + (u.source === 'former_dependents' ? ' <span class="src">former Dependent Products list</span>' : '') + '</li>'; }).join('') + '</ul></details>');
      }
      var hosted = rel.hosts || [];
      if (hosted.length) {
        out.push('<details><summary><b>Hosts ' + hosted.length + ' product' + (hosted.length === 1 ? '' : 's') + ' inside its package</b></summary><ul class="ags">' +
          hosted.map(function (h2) { return '<li>' + esc(h2.name) + (h2.provider ? ' <span class="src">' + esc(h2.provider) + '</span>' : '') + (h2.own_listing ? ' · ' + link(h2.own_listing, 'own listing') : '') + '</li>'; }).join('') + '</ul></details>');
      }
      (rel.hosted_in || []).forEach(function (hi) { out.push('<p class="flag">Also runs inside ' + link(hi.id) + '’s package as “' + esc(hi.name) + '”.</p>'); });
    }
    var atos = (x.atos || []).filter(function (a) { return !a.pmo; });
    var pmo = (x.atos || []).filter(function (a) { return a.pmo; });
    if (atos.length || pmo.length) {
      var gone = atos.filter(function (a) { return a.state === 'gone'; });
      out.push('<details' + (gone.length ? ' open' : '') + '><summary><b>Agency ATOs on record: ' + atos.length + '</b>' +
        (gone.length ? ' · ' + gone.length + ' no longer published<sup class="lg">*</sup>' : '') + '</summary><table>' +
        atos.map(function (a) {
          var srcs = Object.keys(a.sources).map(function (k) { var s = a.sources[k]; return (SRC[k] || k) + ' ' + (fmtDate(s.first) || s.first) + '–' + (fmtDate(s.last) || s.last); });
          return '<tr><th>' + esc(a.agency) + (a.state === 'gone' ? '<sup class="lg">*</sup>' : '') + '</th><td class="v">' +
            ({ published: 'Published', as_parent: 'Published under its parent department', inactive: 'In FedRAMP\u2019s ATO table, marked inactive', gone: 'No longer published' }[a.state] || 'No longer published') +
            (typeof a.under === 'number' && au.length > 1 ? ' · dated under the ' + esc(fmtDate(au[a.under].date) || au[a.under].date) + ' authorization' : '') +
            ' <span class="src">' + esc(srcs.join('; ')) + '</span></td></tr>'; }).join('') + '</table>' +
        (pmo.length ? '<p class="ct">FedRAMP’s data also recorded the FedRAMP PMO itself as an authorizer of this listing until it deleted those records on November 6, 2026.</p>' : '') + '</details>');
    }
    var tl = (x.timeline || []).slice().reverse();
    if (tl.length) {
      var status = tl.filter(function (e) { return e.kind === 'status' || e.kind === 'listing'; });
      var other = tl.filter(function (e) { return e.kind !== 'status' && e.kind !== 'listing'; });
      var item = function (e) {
        var t;
        if (e.kind === 'status') t = (e.from ? esc(e.from) + ' → ' : '') + esc(e.to) + (e.track ? ' <span class="src">' + esc([e.track, e.path, e.class].filter(Boolean).join(' · ')) + '</span>' : '');
        else if (e.kind === 'listing') t = esc(e.text);
        else if (e.kind === 'ato') t = (e.pmo ? 'FedRAMP PMO' : esc(e.agency)) + ' ATO ' + esc(e.text) + (e.shown_as ? ' (as ' + esc(e.shown_as) + ')' : '');
        else t = esc(e.label || e.field) + ': ' + (e.from !== null && e.from !== undefined ? esc(val(e.from)) + ' → ' : '') + (e.to === null ? '<i>emptied</i>' : esc(val(e.to)));
        return '<li class="' + (e.kind === 'status' ? 'st' : '') + '"><span class="d">' + esc(fmtDate(e.date) || e.date) + '</span><span>' + t +
          ' <span class="src">' + esc(SRC[e.source] || e.source) + '</span></span></li>';
      };
      out.push('<h3>Timeline</h3><p class="ct">Status changes back to ' + esc((status[status.length - 1] || tl[tl.length - 1]).date.slice(0, 4)) +
        ', newest first. FedRAMP backfilled much of its status changelog in October 2026, so older dates are as FedRAMP recorded them.</p><ol class="tl">' +
        status.map(item).join('') + '</ol>');
      if ((x.record_changes || []).length) out.push(renderRecordChanges(x.record_changes));
      if (other.length) out.push('<details><summary>' + other.length + ' field and ATO changes</summary><ol class="tl">' + other.map(item).join('') + '</ol></details>');
    }
    return out.join('');
  }

  function select(id, opts) {
    var r = byId[id];
    if (!r) return;
    selected = r;
    renderCard(r);
    Array.prototype.forEach.call(rowsEl.querySelectorAll('.lk-it'), function (b) {
      var on = b.getAttribute('data-id') === id;
      b.setAttribute('aria-current', on ? 'true' : 'false');
      if (on && !mobile.matches) {
        // Scroll only the list, never the page, so a deep link doesn't jump the window.
        var br = b.getBoundingClientRect(), lr = rowsEl.getBoundingClientRect();
        if (br.top < lr.top || br.bottom > lr.bottom) rowsEl.scrollTop += br.top - lr.top - rowsEl.clientHeight / 3;
      }
    });
    Array.prototype.forEach.call(tbl.querySelectorAll('tr[data-id]'), function (t) {
      t.setAttribute('aria-current', t.getAttribute('data-id') === id ? 'true' : 'false');
    });
    setUrl(id);
    document.title = r.n + ' — FedRAMP usability lookup | Archstone Security';
    if (mobile.matches || view === 'table') document.body.classList.add('lk-open');
    panel.scrollTop = 0;
    if (!opts || !opts.quiet) {
      var h = document.getElementById('lk-h');
      if (h) h.focus({ preventScroll: !mobile.matches });
    }
  }

  function closeMobile() {
    document.body.classList.remove('lk-open');
    if (view === 'table') setUrl(null);
    if (lastBtn && document.body.contains(lastBtn)) lastBtn.focus();
  }

  rowsEl.addEventListener('click', function (e) {
    var b = e.target.closest('.lk-it');
    if (!b) return;
    lastBtn = b;
    select(b.getAttribute('data-id'));
  });
  tbl.addEventListener('click', function (e) {
    var s = e.target.closest('[data-sort]');
    if (s) {
      var k = s.getAttribute('data-sort'), c = COLS.filter(function (x) { return x.k === k; })[0];
      var first = c.first || 1;
      if (sortK !== k) { sortK = k; sortDir = first; }
      else if (sortDir === first) sortDir = -first;
      else { sortK = ''; sortDir = 0; }
      renderList();
      var again = tbl.querySelector('[data-sort="' + k + '"]');
      if (again) again.focus();
      return;
    }
    var row = e.target.closest('tr[data-id]');
    if (!row) return;
    lastBtn = row.querySelector('.nm');
    select(row.getAttribute('data-id'));
  });
  scrim.addEventListener('click', closeMobile);
  Array.prototype.forEach.call(document.querySelectorAll('.lk-view button'), function (b) {
    b.addEventListener('click', function () { setView(b.getAttribute('data-view')); });
  });
  card.addEventListener('click', function (e) {
    if (e.target.closest('[data-back]')) { closeMobile(); return; }
    var g = e.target.closest('[data-go]');
    if (g) select(g.getAttribute('data-go'));
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && document.body.classList.contains('lk-open')) closeMobile();
  });
  [q, fTrack, fStatus, fCui].forEach(function (el) {
    el.addEventListener(el === q ? 'input' : 'change', function () { if (DATA) renderList(); if (view === 'table' && el === q) setUrl(null); });
  });

  fetch('listings.json?v=%%SNAP%%').then(function (res) {
    if (!res.ok) throw new Error(res.status);
    return res.json();
  }).then(function (d) {
    DATA = d;
    function hay(s) { return (' ' + s).toLowerCase().replace(/[^a-z0-9]+/g, ' '); }
    d.listings.forEach(function (r) {
      byId[r.id] = r;
      r._base = hay(r.p + ' ' + r.n + ' ' + r.id + ' ' + r.a);
      r._hay = r.sv ? r._base + hay(r.sv.join(' ')) : r._base;
    });
    d.hosted.forEach(function (r) {
      var h = byId[r.host];
      byId[r.id] = r;
      r._hay = hay(r.n + ' ' + r.p + ' ' + h.n + ' ' + h.p + ' ' + h.id);
    });
    ALL = d.listings.concat(d.hosted);
    document.getElementById('lk-legend').innerHTML = ['lev', 'dec', 'no', 'wait'].map(badge).join('');
    var params = new URLSearchParams(location.search);
    if (params.get('q')) q.value = params.get('q');
    var saved = null;
    try { saved = localStorage.getItem('lk-view'); } catch (e) {}
    setView(params.get('view') || (params.get('id') ? 'list' : saved) || 'list', true);
    var id = params.get('id');
    if (id && byId[id]) select(id, { quiet: true });
    else if (params.get('q')) {
      var first = rowsEl.querySelector('.lk-it');
      if (first && !mobile.matches) select(first.getAttribute('data-id'), { quiet: true });
    }
  }).catch(function () {
    count.textContent = 'The listing data didn’t load. Reload the page, or open listings.json directly.';
  });
})();
</script>
</body>
</html>
"""


def nav_css() -> str:
    """The navigation block from the adoption page's stylesheet, so both pages draw the same header."""
    start = bp.CSS.index("/* Site navigation:")
    end = bp.CSS.index(".eyebrow{", start)
    return bp.CSS[start:end].strip()


def render(snap: str, digest: str, snapname: str, n: int, nav_items: list) -> str:
    human = bp.fmt_date(snap)
    out = PAGE
    for k, v in {
        "%%NAVCSS%%": nav_css(),
        "%%NAVJS%%": bp.NAV_JS,
        "%%NAV%%": bp.render_nav(nav_items or bp.FALLBACK_NAV),
        "%%SNAPNAME%%": html.escape(snapname),
        "%%DIGEST%%": digest[:12],
        "%%SNAPHUMAN%%": html.escape(human),
        "%%SNAP%%": snap,
        "%%N%%": str(n),
        "%%SITE%%": bp.SITE,
        "%%PATH%%": PAGE_PATH,
        "%%MARKET%%": bp.MARKETPLACE_URL,
    }.items():
        out = out.replace(k, v)
    if "%%" in out:
        sys.exit("build_lookup: unreplaced template token in page")
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--snapshot", required=True, type=Path)
    ap.add_argument("--rules", required=True, type=Path)
    ap.add_argument("--overrides", required=True, type=Path)
    ap.add_argument("--hosted", required=True, type=Path, help="hand-maintained list of hosting platforms (data/fedramp/hosted-services.json)")
    ap.add_argument("--assessors", type=Path)
    ap.add_argument("--nav-source", type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--raw-dir", type=Path, help="earlier snapshots, to keep certification dates the export has dropped")
    ap.add_argument("--legacy", type=Path, help="frozen traditional fields from freeze_legacy.py (data/fedramp/legacy/)")
    ap.add_argument("--ato-ledger", type=Path, help="data/fedramp/ato-ledger.json, for the PMO's own authorization dates")
    ap.add_argument("--history-index", type=Path, help="build_history.py index: listings no longer on the marketplace, searchable with their history")
    args = ap.parse_args()

    bp.load_genuine_gsa(args.ato_ledger)
    products, digest = bp.load_snapshot(args.snapshot)
    legacy = bp.apply_legacy(products, bp.load_legacy(args.legacy))
    bp.apply_pmo_dates(products, args.ato_ledger)
    bp.apply_ledger_20x(products, args.ato_ledger)
    if args.raw_dir:
        bp.carry_dates(args.raw_dir, args.snapshot, products)
        bp.carry_impact(args.raw_dir, args.snapshot, products)
    bp.require_impact(products)
    if args.raw_dir:
        bp.require_sponsors(args.raw_dir, args.snapshot, products)
    snap = bp.snapshot_date(args.snapshot)
    bp.load_assessors(args.assessors)
    rules = load_rules(args.rules)
    ov = json.loads(args.overrides.read_text(encoding="utf-8"))
    listings = build_listings(products, rules, ov)
    hosted = add_services(products, listings, json.loads(args.hosted.read_text(encoding="utf-8")))
    add_flags(products, listings, snap)
    if args.history_index and args.history_index.exists():
        for o in json.loads(args.history_index.read_text(encoding="utf-8"))["off_marketplace"]:
            if not (o.get("n") or o.get("p")):
                continue
            t = o.get("track") or ""
            listings.append({"id": o["id"], "p": o.get("p") or "", "n": o.get("n") or o["id"], "pk": bp.provider_key(o.get("p") or ""),
                             "t": t, "tl": track_label(t) if t else "Unknown", "tk": "trad" if is_trad(t) or not t else "20x",
                             "s": "Not on the marketplace", "c": "", "i": "", "path": "", "d": "", "ag": [], "a": "",
                             "case": "off_market", "cui": False, "gone": o.get("last_date") or "",
                             **({"was": o["last_status"]} if o.get("last_status") else {})})

    # Agencies repeat across hundreds of listings; send each name once and index it.
    agencies = sorted({a for r in listings for a in r["ag"]})
    idx = {a: i for i, a in enumerate(agencies)}
    for r in listings:
        r["ag"] = [idx[a] for a in r["ag"]]

    payload = {
        "snapshot": snap,
        "snapshotHuman": bp.fmt_date(snap),
        "sha256": digest,
        "rules": {"states": rules["states"], "rows": rules["rows"], "cases": rules["cases"],
                  "hostedBanner": rules["hosted_banner"], "hostBanner": rules["host_banner"],
                  "pilotBanner": rules["pilot_banner"], "classABanner": rules["class_a_banner"]},
        "agencies": agencies,
        **({"legacy": {**legacy, "human": bp.fmt_date(legacy["date"])}} if legacy else {}),
        "listings": listings,
        "hosted": hosted,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=False)
    (args.out / "listings.json").write_text(data + "\n", encoding="utf-8")
    page = render(snap, digest, args.snapshot.name, len(listings), bp.read_nav(args.nav_source))
    (args.out / "index.html").write_text(page, encoding="utf-8")

    from collections import Counter
    cases = Counter(r["case"] for r in listings)
    print(f"build_lookup: {len(listings)} listings from {args.snapshot.name}; "
          f"{len(hosted)} hosted products; {sum(r['cui'] for r in listings)} meet 7012; cases {dict(sorted(cases.items()))}; "
          f"listings.json {len(data.encode()) // 1024} KB")


if __name__ == "__main__":
    main()
