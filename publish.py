#!/usr/bin/env python3
"""Builds the results page from the rounds of one complete comparison and the results already on the page.

  publish.py --rounds DIR --expected '[0,1,2]' --runner L --run-id N --previous URL_OR_FILE --out _site
  publish.py ... --new-page     starts from site/saved-results.json, or from nothing when that file does not exist

It copies only known fields, checks every value of the result against a strict description, and stops with an error
when anything is missing, unknown or too large. Then nothing is published and the page stays as it is.
"""
import argparse, datetime, json, math, os, re, shutil, statistics, sys, urllib.error, urllib.request

import bench

HERE, CFG, METRICS = bench.HERE, bench.CFG, list(bench.METRICS)
MAX_BYTES, MAX_HISTORY = 3_000_000, 250
LIBRARIES = list(dict.fromkeys([*bench.PINS["libraries"], *(c["lib"] for c in CFG["configs"].values())])) + CFG.get("retiredLibraries", [])
CONFIGS = list(CFG["configs"]) + CFG.get("retiredConfigs", [])


class Refused(Exception): pass


# ---- the strict description of the published file ---------------------------
def fail(at, why): raise Refused(f"{at}: {why}")
def yes_no(v, at):
    if not isinstance(v, bool): fail(at, "not yes or no")
def number(lo=0, hi=1e9):
    def f(v, at):
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi: fail(at, "not a number in range")
    return f
def whole(lo=0, hi=10**12):
    def f(v, at):
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi: fail(at, "not a whole number in range")
    return f
def one_of(*words):
    def f(v, at):
        if not isinstance(v, str) or v not in words: fail(at, "unknown word")
    return f
def text(pattern):
    def f(v, at):
        if not isinstance(v, str) or not re.fullmatch(pattern, v): fail(at, "text of another form")
    return f
def maybe(rule): return lambda v, at: None if v is None else rule(v, at)
def many(rule, lo=0, hi=1000):
    def f(v, at):
        if not isinstance(v, list) or not lo <= len(v) <= hi: fail(at, "not a list of allowed length")
        for i, x in enumerate(v): rule(x, f"{at}[{i}]")
    return f
def fields(**rules):
    def f(v, at):
        if not isinstance(v, dict) or set(v) != set(rules): fail(at, "missing or unknown field")
        for k, r in rules.items(): r(v[k], f"{at}.{k}")
    return f
def table(keys, rule):
    def f(v, at):
        if not isinstance(v, dict) or not set(v) <= set(keys): fail(at, "unknown name")
        for k, x in v.items(): rule(x, f"{at}.{k}")
    return f


RATIO, COUNT = number(0, 10000), whole(0, 10**10)
NOISE = many(fields(code=one_of("stealCores", "otherCores", "serverBusy", "serverFault", "lostInServer", "coreSpeed", "referenceMissing", *(f"reference:{k}" for k in METRICS)), config=maybe(one_of(*CONFIGS)), value=maybe(number(0, 10000))), 0, 100)
ENTRY = dict(cell=one_of(*CFG["cells"]), connections=whole(1, 10000), date=text(r"20\d\d-[01]\d-[0-3]\d"), runId=whole(), runner=one_of(*CFG["runners"]["allowed"]), cpus=many(text(r"[A-Za-z0-9 ()@.,+_-]{1,64}"), 1, 16),
             rounds=whole(1, 64), noisyRounds=whole(0, 64), reference=one_of(*CONFIGS), referenceGap=maybe(many(number(1, 10000), 2, 2)), versions=table(LIBRARIES, text(r"[0-9A-Za-z.+-]{1,64}")),
             configs=table(CONFIGS, fields(library=one_of(*LIBRARIES), runtime=one_of("node", "bun", "go", "rust"), upcoming=yes_no, ratio=table(METRICS, many(RATIO, 3, 3)), value=table(METRICS, number()),
                                           messages=fields(runs=COUNT, brokeOff=COUNT, overloaded=table(bench.PHASES, COUNT), counts=table(bench.COUNTS, COUNT)))))
PHASE = fields(overloaded=COUNT, counts=table(bench.COUNTS, COUNT), failedWhy=table(bench.REASONS, COUNT))
ROUND = fields(round=whole(0, 10**7), cpu=ENTRY["cpus"], noise=NOISE, ratios=table(CONFIGS, table(METRICS, RATIO)),
               runs=many(fields(config=one_of(*CONFIGS), status=one_of(*bench.STATUS), correct=yes_no, overloaded=many(one_of(*bench.PHASES), 0, 5), metrics=table(METRICS, maybe(number()))), 1, 40))
PAGE = fields(schema=lambda v, at: None if v == 1 and v is not True else fail(at, "another schema"), name=one_of(CFG["name"]), repository=one_of(CFG["repository"]),
              metrics=table(METRICS, fields(title=one_of(*(m[0] for m in bench.METRICS.values())), unit=one_of("ms", "MB", "s"), digits=whole(0, 4))),
              cells=table(CFG["cells"], whole(1, 10000)), configs=many(one_of(*CONFIGS), 1, 40), history=many(fields(**ENTRY), 0, MAX_HISTORY), latest=table(CFG["cells"], fields(runId=whole(), rounds=many(ROUND, 1, 64), phases=table(CONFIGS, table(bench.PHASES, PHASE)))))


# ---- one comparison -----------------------------------------------------------
def comparison(rounds, expected, runner, run_id, date):
    if [r["round"] for r in rounds] != sorted(expected) or len({r["cell"] for r in rounds}) != 1: raise Refused("the comparison is not complete")
    cell, names, ref = rounds[0]["cell"], bench.configs(rounds[0]["cell"]), CFG["reference"]
    for r in rounds:
        if sorted(x["config"] for x in r["runs"]) != sorted(names + [ref]): raise Refused(f"round {r['round']} is not complete")
        if any(x["status"].startswith("server-") or x["status"] == "run-killed" for x in r["runs"]): raise Refused(f"round {r['round']}: a run failed for a reason outside the libraries")
        if len(bench.ref_runs(r)) != 2: raise Refused(f"round {r['round']}: the reference did not finish twice")
        if not all(bench.analyze.adds_up({**p["counts"], "failedWhy": p["failedWhy"]}) for x in r["runs"] for p in x["phases"].values()): raise Refused(f"round {r['round']}: the counts of messages do not add up")
    ratios = [bench.ratios(r) for r in rounds]
    for r, q in zip(rounds, ratios): q[ref] = {k: 1 for k in METRICS if not any(bench.overloaded(x, k) for x in bench.ref_runs(r))}
    configs, phases = {}, {}
    def add(parts, names): return {k: n for k in names if (n := sum(p.get(k, 0) for p in parts))}  # zeros are left out
    for c in names:
        runs = [x for r in rounds for x in r["runs"] if x["config"] == c]; done = [x for x in runs if x["status"] == "ok"]
        series = {k: [q[c][k] for q in ratios if k in q.get(c, {})] for k in METRICS}; values = {k: [x["metrics"][k] for x in done if x["metrics"][k] is not None] for k in METRICS}
        configs[c] = {"library": CFG["configs"][c]["lib"], "runtime": CFG["configs"][c]["runtime"], "upcoming": CFG["configs"][c].get("upcoming", False), "ratio": {k: [round(f(v), 4) for f in (statistics.median, min, max)] for k, v in series.items() if v}, "value": {k: round(statistics.median(v), 4) for k, v in values.items() if v},
                      "messages": {"runs": len(runs), "brokeOff": len(runs) - len(done), "overloaded": {n: k for n in bench.PHASES if (k := sum(n in bench.overloaded(x) for x in runs))}, "counts": add([p["counts"] for x in runs for p in x["phases"].values()], bench.COUNTS)}}
        phases[c] = {n: {"overloaded": sum(p["overloaded"] for p in x), "counts": add([p["counts"] for p in x], bench.COUNTS), "failedWhy": add([p["failedWhy"] for p in x], bench.REASONS)} for n in bench.PHASES if (x := [r["phases"][n] for r in runs if n in r["phases"]])}
    cpu = lambda r: f"{r['machine']['cpu']}, {r['machine']['cores']} cores"; gap = bench.reference_gap(rounds)
    entry = {"cell": cell, "connections": CFG["cells"][cell]["n"], "date": date, "runId": run_id, "runner": runner, "cpus": sorted({cpu(r) for r in rounds}), "rounds": len(rounds), "noisyRounds": sum(bool(r["noise"]) for r in rounds),
             "reference": ref, "referenceGap": gap and [round(x, 4) for x in gap], "versions": {k: v["version"] for k, v in bench.PINS["libraries"].items()}, "configs": configs}
    detail = {"runId": run_id, "phases": phases, "rounds": [{"round": r["round"], "cpu": [cpu(r)], "noise": [{k: x[k] for k in ("code", "config", "value")} for x in r["noise"]], "ratios": {c: {k: round(v, 4) for k, v in m.items()} for c, m in q.items()},
              "runs": [{"config": x["config"], "status": x["status"], "correct": x["correct"], "overloaded": bench.overloaded(x), "metrics": {k: x["metrics"][k] for k in METRICS}} for x in r["runs"]]} for r, q in zip(rounds, ratios)]}
    return entry, detail


def previous(source):
    """The published results. Only a valid file is accepted; a page that is missing, broken or unreachable stops everything."""
    try:
        if re.match(r"https://", source): raw = urllib.request.urlopen(urllib.request.Request(source, headers={"cache-control": "no-cache"}), timeout=30).read(MAX_BYTES + 1)
        else: raw = open(source, "rb").read(MAX_BYTES + 1)
    except (OSError, urllib.error.URLError) as e: raise Refused(f"the published results could not be read ({getattr(e, 'code', type(e).__name__)}). For the very first page, or after a loss, start the workflow with \"new page\"")
    if len(raw) > MAX_BYTES: raise Refused("the published results are too large")
    try: old = json.loads(raw)
    except ValueError: raise Refused("the published results are not JSON")
    PAGE(old, "published")
    return old


def merge(old, entry, detail):
    history = [e for e in (old or {}).get("history", []) if e["runId"] != entry["runId"]] + [entry]  # a repeated job replaces its own entry
    return {"schema": 1, "name": CFG["name"], "repository": CFG["repository"], "metrics": {k: {"title": t, "unit": u, "digits": d} for k, (t, u, d) in bench.METRICS.items()},
            "cells": {k: c["n"] for k, c in CFG["cells"].items() if "notReady" not in c}, "configs": CONFIGS, "history": history[-MAX_HISTORY:], "latest": {**(old or {}).get("latest", {}), entry["cell"]: detail}}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for k in ("--rounds", "--runner", "--out"): p.add_argument(k, required=True)
    p.add_argument("--expected", type=json.loads, required=True); p.add_argument("--run-id", type=int, required=True); p.add_argument("--previous"); p.add_argument("--new-page", action="store_true"); p.add_argument("--date", default=datetime.date.today().isoformat())
    a = p.parse_args(); saved = f"{HERE}/site/saved-results.json"
    try:
        entry, detail = comparison(bench.load(a.rounds), a.expected, a.runner, a.run_id, a.date)
        source = (saved if os.path.exists(saved) else None) if a.new_page else a.previous or CFG["site"] + "/data/results.json"
        page = merge(previous(source) if source else None, entry, detail); PAGE(page, "page")
        raw = json.dumps(page, separators=(",", ":"), allow_nan=False)
        if len(raw) > MAX_BYTES: raise Refused("the page data is too large")
    except (Refused, KeyError, TypeError, ValueError) as e: sys.exit(f"nothing is published: {e if isinstance(e, Refused) else 'a round file has another form'}")
    if not os.path.exists(f"{HERE}/site/index.html"): sys.exit("nothing is published: site/index.html does not exist yet")
    shutil.rmtree(a.out, ignore_errors=True); shutil.copytree(f"{HERE}/site", a.out, ignore=shutil.ignore_patterns("saved-results.json")); os.makedirs(f"{a.out}/data")
    open(f"{a.out}/data/results.json", "w").write(raw); print(f"page with {len(page['history'])} comparisons, {len(raw)} bytes")


if __name__ == "__main__": main()
