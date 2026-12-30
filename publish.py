#!/usr/bin/env python3
"""Adds one run to the published results and builds the page.

  publish.py --look --libraries L --runner R --rounds N      says before a run what it will do to the page, or refuses it
  publish.py --results DIR --expected JOBS --libraries L --runner R --run-id N --out _site
  JOBS is the list of jobs that `bench.py plan` printed. Every size and every round of it must be there.
  publish.py --rebuild --runner R --out _site                builds the page again from the published results, after a change of its texts
  publish.py --gather DIR --libraries L --run-id N           fetches the rounds of earlier runs of the same commit, for a run of some libraries
  --previous URL_OR_FILE   the published results; by default the ones of the site
  --new-page               starts from site/saved-results.json, or from nothing when that file does not exist

Results are kept for each configuration (a library on a runtime). A **set** is everything measured with the same workload, measuring code,
test server, base images and kind of runner (`basis` in bench.py). Only results of one set stand together on the page.
A run of some libraries replaces only their rows, and only when the reference it measured agrees with the one of the set.
It needs as many rounds on each processor as the set has. Missing ones can be measured later: all rounds of the same commit are put
together, and the first ones on each processor count, whatever their result.
When the basis changes, a new set begins. The page keeps the old one until every library has a result in the new one.

It copies only known fields, checks every value of the result against a strict description, and stops with an error
when anything is missing, unknown or too large. Then nothing is published and the page stays as it is.
"""
import argparse, datetime, json, math, os, re, shutil, statistics, subprocess, sys, urllib.error, urllib.request
from fractions import Fraction

import bench

HERE, CFG, METRICS = bench.HERE, bench.CFG, list(bench.METRICS)
MAX_BYTES, MAX_HISTORY = 3_000_000, 250
LIBRARIES = list(dict.fromkeys([*bench.PINS["libraries"], *(c["lib"] for c in CFG["configs"].values())])) + CFG.get("retiredLibraries", [])
CONFIGS = list(CFG["configs"]) + CFG.get("retiredConfigs", [])


class Refused(Exception): pass
class Flagged(Refused): pass  # the reference does not agree with the one of the set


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
def fields(may=(), **rules):
    def f(v, at):
        if not isinstance(v, dict) or not set(rules) - set(may) <= set(v) <= set(rules): fail(at, "missing or unknown field")
        for k in v: rules[k](v[k], f"{at}.{k}")
    return f
def table(keys, rule):
    def f(v, at):
        if not isinstance(v, dict) or not set(v) <= set(keys): fail(at, "unknown name")
        for k, x in v.items(): rule(x, f"{at}.{k}")
    return f


RATIO, COUNT = number(0, 10000), whole(0, 10**10)
WORD12 = text(r"[0-9a-f]{12}")
NOISE = many(fields(code=one_of("stealCores", "otherCores", "serverBusy", "serverFault", "lostInServer", "coreSpeed", "referenceMissing", *(f"reference:{k}" for k in METRICS)), config=maybe(one_of(*CONFIGS)), value=maybe(number(0, 10000))), 0, 100)
DATE, CPUS = text(r"20\d\d-[01]\d-[0-3]\dT[0-2]\d:[0-5]\dZ"), many(text(r"[A-Za-z0-9 ()@.,+_-]{1,64}"), 1, 16)
CELLS = [c for c, x in CFG["cells"].items() if not x.get("onlyCheck")]
GAP = maybe(many(number(1, 10000), 2, 2))
PHASE = fields(overloaded=COUNT, counts=table(bench.COUNTS, COUNT), failedWhy=table(bench.REASONS, COUNT))
SIZE = fields(may=("ran", "repeated", "rejected"), rejected=whole(1, 1), ran=whole(1, 1000), repeated=whole(1, 1000), connections=whole(1, 10000), noisyRounds=whole(0, 64), referenceGap=GAP, ratio=table(METRICS, many(RATIO, 3, 3)), value=table(METRICS, number()),
              messages=fields(runs=COUNT, brokeOff=COUNT, overloaded=table(bench.PHASES, COUNT), counts=table(bench.COUNTS, COUNT)), phases=table(bench.PHASES, PHASE))
ENTRY = fields(set=WORD12, config=one_of(*CONFIGS), library=one_of(*LIBRARIES), version=text(r"[0-9A-Za-z.+-]{1,64}"), runtime=one_of("node", "bun", "go", "rust"), upcoming=yes_no, adapter=WORD12, commit=text(r"[0-9a-f]{40}"),
               date=DATE, runId=whole(), runnerImages=many(text(r"[A-Za-z0-9 ._-]{0,64}"), 1, 64), cpus=CPUS, rounds=whole(1, 64), sizes=table(CELLS, SIZE))
SET = fields(basis=fields(workload=WORD12, harness=WORD12, server=WORD12, images=WORD12, runner=one_of(*CFG["runners"]["allowed"])), runId=whole(), date=DATE, rounds=whole(1, 64),
             reference=table(CELLS, table(METRICS, fields(value=number(), rounds=many(number(), 2, 2), pair=many(number(0, 100), 2, 2)))))
ROUND = fields(round=whole(0, 10**7), cpu=CPUS, noise=NOISE, ratios=table(CONFIGS, table(METRICS, RATIO)),
               runs=many(fields(config=one_of(*CONFIGS), status=one_of(*bench.STATUS), correct=yes_no, overloaded=many(one_of(*bench.PHASES), 0, 5), metrics=table(METRICS, maybe(number()))), 1, 40))
def every(key, rule):
    def f(v, at):
        if not isinstance(v, dict) or len(v) > 1000: fail(at, "not a table")
        for k, x in v.items(): key(k, at); rule(x, f"{at}.{k}")
    return f
PAGE = fields(schema=lambda v, at: None if v == 2 and v is not True else fail(at, "another schema"), name=one_of(CFG["name"]), repository=one_of(CFG["repository"]),
              metrics=table(METRICS, fields(title=one_of(*(m[0] for m in bench.METRICS.values())), unit=one_of("ms", "MB", "s"), digits=whole(0, 4))),
              current=WORD12, sets=every(WORD12, SET), history=many(ENTRY, 0, MAX_HISTORY), runs=every(text(r"[0-9]{1,15}"), table(CELLS, many(ROUND, 1, 64))))


# ---- one run ----------------------------------------------------------------------
def version(lib): return bench.PINS["libraries"][lib]["version"] + (f"+{c[:12]}" if (c := bench.PINS["libraries"][lib].get("commit")) else "")
def adapter(runtime): return bench.sha(*(open(f"{HERE}/{f}", "rb").read() for f in {"go": ("clients/go/main.go", "clients/go/memstore.go"), "rust": ("clients/rust/src/main.rs",)}.get(runtime, ("clients/node/libs.mjs",))))
def set_id(basis): return bench.sha(json.dumps(basis, sort_keys=True))
def whole_round(r, k):
    """The reference in one round: the mean of its two runs, and how far the first lies from it."""
    x = bench.ref_runs(r)
    if any(bench.overloaded(z, k) or not z["metrics"][k] for z in x): return None
    mean = statistics.geometric_mean([z["metrics"][k] for z in x]); return mean, x[0]["metrics"][k] / mean


def rejected(runs):
    """Whether every failed send in these runs of a library comes with its own rejection of the kind that the test server causes.
    One failure without it is enough for a no: then something else may be wrong, and the page must not excuse it."""
    failed = 0
    for r in runs:
        n = {k: sum(p["counts"][k] for p in r["phases"].values()) for k in ("notSent", "notStarted", "failed")}
        if not n["notSent"] and not n["failed"]: continue
        if n["notStarted"] or not n["failed"] or r.get("logLines", {}).get(CFG["serverRejections"]["line"], 0) != n["failed"]: return False
        failed += n["failed"]
    return failed > 0


def comparison(rounds, expected, names):
    """One size of a run: ({config: result}, the reference, details)."""
    if [r["round"] for r in rounds] != sorted(expected): raise Refused("the run is not complete: a round is missing")
    cell, ref = rounds[0]["cell"], CFG["reference"]
    for r in rounds:
        if sorted(x["config"] for x in r["runs"]) != sorted(names + [ref]): raise Refused(f"round {r['round']} is not complete")
        if any(x["status"].startswith("server-") or x["status"] == "run-killed" for x in r["runs"]): raise Refused(f"round {r['round']}: a run failed for a reason outside the libraries")
        if len(bench.ref_runs(r)) != 2: raise Refused(f"round {r['round']}: the reference did not finish twice")
        if not all(bench.analyze.adds_up({**p["counts"], "failedWhy": p["failedWhy"]}) for x in r["runs"] for p in x["phases"].values()): raise Refused(f"round {r['round']}: the counts of messages do not add up")
    ratios = [bench.ratios(r) for r in rounds]
    for r, q in zip(rounds, ratios): q[ref] = {k: 1 for k in METRICS if whole_round(r, k)}
    results, gap = {}, bench.reference_gap(rounds)
    def add(parts, names): return {k: n for k in names if (n := sum(p.get(k, 0) for p in parts))}  # zeros are left out
    for c in names:
        runs = [x for r in rounds for x in r["runs"] if x["config"] == c]; done = [x for x in runs if x["status"] == "ok"]
        series = {k: [q[c][k] for q in ratios if k in q.get(c, {})] for k in METRICS}; values = {k: [x["metrics"][k] for x in done if x["metrics"][k] is not None] for k in METRICS}
        results[c] = {"connections": CFG["cells"][cell]["n"], "noisyRounds": sum(bool(r["noise"]) for r in rounds), "referenceGap": gap and [round(x, 4) for x in gap],
                      "ratio": {k: [round(f(v), 4) for f in (statistics.median, min, max)] for k, v in series.items() if v}, "value": {k: round(statistics.median(v), 4) for k, v in values.items() if v},
                      "messages": {"runs": len(runs), "brokeOff": len(runs) - len(done), "overloaded": {n: k for n in bench.PHASES if (k := sum(n in bench.overloaded(x) for x in runs))}, "counts": add([p["counts"] for x in runs for p in x["phases"].values()], bench.COUNTS)},
                      "phases": {n: {"overloaded": sum(p["overloaded"] for p in x), "counts": add([p["counts"] for p in x], bench.COUNTS), "failedWhy": add([p["failedWhy"] for p in x], bench.REASONS)} for n in bench.PHASES if (x := [r["phases"][n] for r in runs if n in r["phases"]])}}
        both = {c} if len(names) == len(need()) else {c, ref}  # a library measured on its own also names the repeats of the reference beside it
        if n := sum(bool(x.get("repeated")) for r in rounds for x in r["runs"] if x["config"] in both): results[c]["repeated"] = n
        if CFG["configs"][c]["lib"] == CFG["serverRejections"]["library"] and rejected(runs): results[c]["rejected"] = 1
    reference = {}
    for k in METRICS:
        x = [v for r in rounds if (v := whole_round(r, k))]
        if 2 * len(x) > len(rounds): m = [a for a, _ in x]; far = [f for _, a in x for f in (a, 1 / a)]; reference[k] = {"value": round(statistics.median(m), 4), "rounds": [round(min(m), 4), round(max(m), 4)], "pair": [round(min(far), 4), round(max(far), 4)]}
    detail = [{"round": r["round"], "cpu": [cpu(r)], "noise": [{k: x[k] for k in ("code", "config", "value")} for x in r["noise"]], "ratios": {c: {k: round(v, 4) for k, v in m.items()} for c, m in q.items()},
               "runs": [{"config": x["config"], "status": x["status"], "correct": x["correct"], "overloaded": bench.overloaded(x), "metrics": {k: x["metrics"][k] for k in METRICS}} for x in r["runs"]]} for r, q in zip(rounds, ratios)]
    return results, reference, detail


def cpu(r): return f"{r['machine']['cpu']}, {r['machine']['cores']} cores"


def valid(r, names):
    """Whether a round can count: nothing outside the libraries stopped it, and the reference finished twice. What the libraries themselves did plays no part."""
    return sorted(x["config"] for x in r["runs"]) == sorted(names + [CFG["reference"]]) and len(bench.ref_runs(r)) == 2 and not any(x["status"].startswith("server-") or x["status"] == "run-killed" for x in r["runs"])


def fewer(libs):
    """The one exception in bench.json: rounds of a library from a named commit are published although one kind of processor has too few of them. The page then shows how many each kind has."""
    x = CFG["single"].get("fewer"); return x if x and libs == [x["library"]] else None


def choose(table, rounds, libs):
    """The rounds that count for some libraries: on each processor the first ones that ran, as many as the published run has there and at least two.
    Only the processor and the order decide, never a result. Returns them and {size: how many ran}."""
    out, ran, short, least, few = [], {}, [], CFG["single"]["minRoundsPerProcessor"], fewer(libs); names = bench.configs(bench.ready()[0], libs)
    for cell in bench.ready():
        mine = sorted((r for r in rounds if r["cell"] == cell), key=lambda r: r["round"]); ran[cell] = len(mine)
        if len({r["round"] for r in mine}) != len(mine): raise Refused("a round is there twice")
        for t, was in types(table[cell]).items():
            k = max(least, len(was)); x = [r for r in mine if cpu(r) == t and valid(r, names)][:k]; out += x
            if len(x) < k and not few: short.append(f"{CFG['cells'][cell]['n']} connections: {len(x)} of {k} on {t}")
    if short: raise Refused("more rounds are needed. " + "; ".join(short) + ". Start more rounds of these sizes from the same commit, then \"add\"")
    return sorted(out, key=lambda r: r["round"]), ran


def gather(out, run_id, libs, old):
    """Fetches the rounds of all earlier runs of this commit since these libraries were last published. None is left out, so nobody can choose between them."""
    last = max((e["runId"] for e in old["history"] if e["library"] in libs), default=0)
    gh = lambda *c: subprocess.run(["gh", *c], check=True, capture_output=True, text=True).stdout; repo = CFG["repository"]
    runs = json.loads(gh("api", f"repos/{repo}/actions/workflows/benchmark.yml/runs?head_sha={(fewer(libs) or {}).get('commit') or os.environ['GITHUB_SHA']}&per_page=100"))
    if runs["total_count"] > 100: raise Refused("too many runs of this commit")
    for r in runs["workflow_runs"]:
        if not last < r["id"] < run_id: continue
        if r["status"] != "completed": raise Refused(f"run {r['id']} has not ended")
        files = json.loads(gh("api", f"repos/{repo}/actions/runs/{r['id']}/artifacts?per_page=100")); names = [x for x in files["artifacts"] if x["name"].startswith("round-")]
        if files["total_count"] > 100 or any(x["expired"] for x in names): raise Refused(f"rounds of run {r['id']} are not there any more. Start again with a new commit")
        if names: gh("run", "download", str(r["id"]), "-R", repo, "-p", "round-*", "-D", f"{out}/{r['id']}")
        print(f"run {r['id']}: {len(names)} rounds")


def run_of(rounds, jobs, libs, runner, run_id, date, count=None, ran=None):
    """A whole run: all sizes, the same number of rounds of each, everything measured with the pinned basis. Something missing or one too many stops it.
    `count` and `ran` come with rounds that were chosen for a published set: its number of rounds, and how many ran at each size."""
    cells = bench.ready(); plan = {c: [j["round"] for j in jobs if j["cell"] == c] for c in {j["cell"] for j in jobs}}
    if set(plan) != set(cells) or {r["cell"] for r in rounds} != set(cells): raise Refused("not every size is there")
    n = count or len(plan[cells[0]])
    if not count and {len(p) for p in plan.values()} != {n}: raise Refused("the sizes have different numbers of rounds")
    if n < CFG["rounds"]["publishMin"]: raise Refused(f"the page needs at least {CFG['rounds']['publishMin']} rounds")
    want = bench.basis(runner)
    if any(r["basis"] != want for r in rounds): raise Refused("a round was measured with another workload, measuring code, test server or runner")
    if len({r["commit"] for r in rounds}) != 1: raise Refused("the rounds come from different commits")
    names = bench.configs(cells[0], libs); parts = {c: comparison([r for r in rounds if r["cell"] == c], plan[c], names) for c in cells}; key = set_id(want)
    for c in ran or (): parts[c] = ({k: {**x, "ran": ran[c]} for k, x in parts[c][0].items()}, *parts[c][1:])
    same = {"set": key, "commit": rounds[0]["commit"], "date": date, "runId": run_id, "runnerImages": sorted({r["runnerImage"] for r in rounds}), "cpus": sorted({cpu(r) for r in rounds}), "rounds": n}
    entries = [{**same, "config": c, "library": (x := CFG["configs"][c])["lib"], "version": version(x["lib"]), "runtime": x["runtime"], "upcoming": x.get("upcoming", False), "adapter": adapter(x["runtime"]), "sizes": {s: parts[s][0][c] for s in cells}} for c in names]
    return {"id": key, "entries": entries, "set": {"basis": want, "runId": run_id, "date": date, "rounds": n, "reference": {s: parts[s][1] for s in cells}}, "detail": {s: parts[s][2] for s in cells}}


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


def need(): return set(bench.configs(bench.ready()[0]))


def rows(page, key):
    """{config: newest result} of one set, for the configurations that are switched on."""
    return {e["config"]: e for e in page["history"] if e["set"] == key and e["config"] in need()}


def types(rounds):
    """{processor: its rounds} of one size."""
    out = {}
    for r in rounds: out.setdefault(", ".join(r["cpu"]), []).append(r)
    return out


def reference(r, k):
    """The reference in one published round: the mean of its two runs. None when one of them was overloaded."""
    x = [z for z in r["runs"] if z["config"] == CFG["reference"]]
    if len(x) != 2 or any(z["status"] != "ok" or bench.PHASE_OF.get(k) in z["overloaded"] or not z["metrics"][k] for z in x): return None
    return statistics.geometric_mean([z["metrics"][k] for z in x])


def usable(stored, detail):
    """Why no library can be added to this set, if there is a reason: on one of its processors the reference has no value to compare with. One round on a processor is enough."""
    for cell, metrics in stored.items():
        for t, rounds in types(detail[cell]).items():
            at = f"at {CFG['cells'][cell]['n']} connections the published run has"
            for k in metrics:
                if all(reference(r, k) is None for r in rounds): raise Refused(f"{at} no round on {t} with a value of the reference for {bench.METRICS[k][0]}. All libraries have to run again")


def agrees(stored, old, new, few=None):
    """Stops a run of some libraries that cannot stand beside the published one. The ratios to the reference depend on the processor, so everything is compared per processor:
    the run needs the same processors at every size, enough rounds on each, and a reference like the published one on each."""
    usable(stored, old); C = CFG["single"]; least = C["minRoundsPerProcessor"]; mix, off = [], []
    for cell, metrics in stored.items():
        a, b = types(old[cell]), types(new[cell]); at = f"at {CFG['cells'][cell]['n']} connections"
        mix += [f"{at} {len(b.get(t, []))} on {t}, needed {least}" for t in a if len(b.get(t, [])) < least and not few] + [f"{at} {len(b[t])} on {t}, which the published run never had" for t in b if t not in a]
        for t in a.keys() & b.keys():
            for k in metrics:
                x, y = ([v for r in part[t] if (v := reference(r, k)) is not None] for part in (a, b))
                tol = C["tolerance"].get(k, C["tolerance"]["default"])
                if few and not y and len(b[t]) < least: continue
                if len(y) < (1 if few else least): off.append(f"{bench.METRICS[k][0]} {at} on {t}: overloaded")
                elif not min(x) / tol <= (m := statistics.median(y)) <= max(x) * tol: off.append(f"{bench.METRICS[k][0]} {at} on {t}: {m:g}, expected {min(x) / tol:g} to {max(x) * tol:g}")
    if mix: raise Refused("the processors of this run do not match the published ones, and the ratios depend on them. Rounds " + "; ".join(sorted(mix)))
    if off: raise Flagged("the reference differs from the published one by more than allowed, so the machines or something else changed. " + "; ".join(sorted(off)))


def middle(pairs):
    """The median of (value, weight). With equal weights it is the ordinary median."""
    pairs = sorted(pairs); half = sum(w for _, w in pairs) / 2; low = high = None; total = 0
    for v, w in pairs:
        total += w
        if low is None and total >= half: low = v
        if high is None and total > half: high = v
    return (low + high) / 2


def weigh(entry, old, new):
    """The result of one library as it would be with the processors of the published run. Each round is compared with the reference beside it, on the same machine;
    then the rounds of a processor together count as much as that processor did in the published run. Counts of messages are only added up."""
    out = json.loads(json.dumps(entry)); c = entry["config"]
    for cell, x in out["sizes"].items():
        a, b = types(old[cell]), types(new[cell]); weight = {t: Fraction(len(a[t]), len(b[t])) for t in a if t in b}; full = sum(len(r) for r in a.values())
        for k in METRICS:
            ratio = [(r["ratios"][c][k], weight[t]) for t, rounds in b.items() for r in rounds if k in r["ratios"].get(c, {})]
            value = [(z["metrics"][k], weight[t]) for t, rounds in b.items() for r in rounds for z in r["runs"] if z["config"] == c and z["status"] == "ok" and z["metrics"][k] is not None]
            x["ratio"].pop(k, None)
            if ratio and 2 * sum(w for _, w in ratio) > full: x["ratio"][k] = [round(float(middle(ratio)), 4), min(v for v, _ in ratio), max(v for v, _ in ratio)]
            if value: x["value"][k] = round(float(middle(value)), 4)
    return out


def unreleased(page, entries):
    """Before a build that is not released gets its first row, the cause of lost or unsent messages has to be found. From then on it is treated like every other library."""
    entries = [e for e in entries if e["library"] not in {x["library"] for x in page["history"]}]
    bad = [f"{e['config']} at {x['connections']} connections: {n['lost']} lost, {n['notSent']} not sent, {x['messages']['brokeOff']} runs stopped early" for e in entries if e["upcoming"] for x in e["sizes"].values()
           if any((n := {k: x["messages"]["counts"].get(k, 0) for k in ("lost", "notSent")}).values()) or x["messages"]["brokeOff"]]
    if bad: raise Flagged("an unreleased build lost messages or could not send them. " + "; ".join(bad))


def merge(old, run):
    """The published results with one run added. A run of all libraries starts its set anew, also its reference. A smaller one replaces only the rows of its libraries."""
    page = json.loads(json.dumps(old)) if old else {"schema": 2, "name": CFG["name"], "repository": CFG["repository"], "current": None, "sets": {}, "history": [], "runs": {}}
    page["metrics"] = {k: {"title": t, "unit": u, "digits": d} for k, (t, u, d) in bench.METRICS.items()}
    key, run_id = run["id"], run["set"]["runId"]; page["history"] = [e for e in page["history"] if e["runId"] != run_id]  # a repeated job replaces its own results
    known = page["sets"].get(key); entries = run["entries"]; unreleased(page, entries)
    if {e["config"] for e in entries} >= need() or not known or known["runId"] == run_id: page["sets"][key] = run["set"]
    else:
        if known["rounds"] != run["set"]["rounds"]: raise Refused(f"this set has {known['rounds']} rounds of each size, the run has {run['set']['rounds']}")
        published = page["runs"][str(known["runId"])]; agrees(known["reference"], published, run["detail"], fewer(list(dict.fromkeys(e["library"] for e in entries if e["config"] != CFG["reference"]))))
        entries = [weigh(e, published, run["detail"]) for e in entries if e["config"] != CFG["reference"]]  # the stored reference stays the one for all rows
    page["history"] += entries; page["runs"][str(run_id)] = run["detail"]
    if not need() - set(rows(page, key)): page["current"] = key
    if not page["current"]: raise Refused("the first results must be a run of all libraries")
    keep = {e["runId"] for k in {page["current"], key} for e in rows(page, k).values()} | {page["sets"][k]["runId"] for k in {page["current"], key}}
    page["runs"] = {k: v for k, v in page["runs"].items() if int(k) in keep}
    old_ones = [e for e in page["history"] if e["runId"] not in keep]
    while old_ones and (len(page["history"]) > MAX_HISTORY or size(page) > MAX_BYTES): page["history"].remove(old_ones.pop(0))
    page["sets"] = {k: v for k, v in page["sets"].items() if k in (page["current"], key) or any(e["set"] == k for e in page["history"])}
    return page


def size(page): return len(json.dumps(page, separators=(",", ":")))


def look(old, libs, runner, rounds):
    """What a run will do to the page, said before it starts."""
    if rounds < CFG["rounds"]["publishMin"] and not (libs and old and set_id(bench.basis(runner)) in old["sets"]): raise Refused(f"the page needs at least {CFG['rounds']['publishMin']} rounds")
    names, want = set(bench.configs(bench.ready()[0], libs)), bench.basis(runner); key = set_id(want)
    if not old:
        if names < need(): raise Refused("the first results must be a run of all libraries")
        return "This run makes the first results page."
    if names >= need(): return "This run measures all libraries. It replaces all rows of the page and the stored reference."
    known = old["sets"].get(key)
    if known:
        detail = old["runs"][str(known["runId"])]; usable(known["reference"], detail); least = CFG["single"]["minRoundsPerProcessor"]
        mix = "; ".join(f"{CFG['cells'][c]['n']} connections: " + ", ".join(f"{len(r)} rounds on {t}" for t, r in sorted(types(detail[c]).items())) for c in sorted(detail, key=lambda c: CFG["cells"][c]["n"]))
    if key == old["current"]: return f"This run replaces only the rows of: {', '.join(libs)}. It is published only with as many rounds on each processor as the published run has, at least {least}, and if the reference agrees on each. All rounds of this commit count together, in the order they ran. Published: {mix}."
    now = old["sets"][old["current"]]; words = {"workload": "the workload", "harness": "the measuring code", "server": "the test server", "images": "the base images", "runner": "the kind of runner"}
    left = sorted(need() - set(rows(old, key)) - names)
    return (f"**Changed since the results on the page: {', '.join(words[k] for k in want if want[k] != now['basis'][k])}. All libraries have to run again.** Old and new results never stand in one table. "
            f"The page keeps the complete results of {now['date'][:10]} until the new ones are complete. " + (f"Still missing after this run: {', '.join(left)}." if left else "They are complete after this run."))


# ---- what the page shows --------------------------------------------------------
KEYS = {"groupP50": "group", "dmP50": "direct", "dmP99": "p99", "firstP50": "first", "cpuMixed": "cpu", "cpuDm": "cpuD", "cpuGroup": "cpuG", "cpuFirst": "cpuF", "peakMB": "mem", "idleMB": "idle", "connectS": "conn"}
SHOWN = {"baileys": "Baileys", "zapo": "Zapo", "hypermeow": "HyperMeow", "whatsmeow": "whatsmeow", "whatsapp-rust": "whatsapp-rust"}
RUNTIME = {"node": "Node", "bun": "Bun", "go": "Go", "rust": "Rust"}


def name(library, version):
    """`Baileys 7.3.0`, `whatsmeow 64f7de6`, `Baileys 7.4.0 build 1` for an unreleased build. The stored results keep the name from versions.json."""
    short = version.split("-")[-1][:7] if version.startswith("v0.0.0-") else version.split("+")[0]
    if n := bench.PINS["libraries"].get(library, {}).get("build"): short += f" build {n}"
    return f"{next(v for k, v in SHOWN.items() if library.startswith(k))} {short}"


def link(library, v):
    """The page of this very version."""
    x = bench.PINS["libraries"].get(library, {}); url = x.get("url", "")
    if "+" in v: return f"{url}/commit/{v.split('+')[1]}"
    return {"npm": f"https://www.npmjs.com/package/{x.get('package')}/v/{v}", "crates.io": f"https://crates.io/crates/{x.get('package')}/{v}"}.get(x.get("source"), f"{url}/commit/{v.split('-')[-1]}")


def mix(page, base, e, cell):
    """[[processor, rounds of this row, rounds of the table]] when a row has too few rounds on a kind of processor, otherwise nothing."""
    a, b = (types(page["runs"][str(x)][cell]) for x in (base["runId"], e["runId"])); least = CFG["single"]["minRoundsPerProcessor"]
    if e["runId"] == base["runId"] or all(len(b.get(t, [])) >= max(least, len(r)) for t, r in a.items()): return []
    return [[t.split(",")[0], len(b.get(t, [])), len(a[t])] for t in sorted(a)]


def shown(page):
    """The sizes and versions for the page. Machines differ from round to round, so a value is the reference of the set times the ratio to it inside the rounds;
    the range is the lowest and highest ratio. A phase that was overloaded in half of the runs or more has no value."""
    base, known = page["sets"][page["current"]], CFG["serverRejections"]; ref, now = CFG["reference"], rows(page, page["current"]); sums = lambda c, *k: sum(c.get(x, 0) for x in k)
    listed = sorted(now.values(), key=lambda e: ([e["library"].startswith(k) for k in SHOWN].index(True), list(CFG["configs"]).index(e["config"]))); sizes = []
    for cell in sorted(base["reference"], key=lambda c: CFG["cells"][c]["n"]):
        stored, out = base["reference"][cell], []
        for e in listed:
            x = e["sizes"][cell]; values, over, m = {}, {}, x["messages"]; busy_ref = now[ref]["sizes"][cell]["messages"]["overloaded"]
            for k, key in KEYS.items():
                busy = m["overloaded"].get(bench.PHASE_OF.get(k), 0)
                if k not in stored and not busy_ref.get(bench.PHASE_OF.get(k)): continue  # not measured at this size
                if busy: over[key] = busy
                if k in stored and k in x["ratio"] and 2 * busy < m["runs"]: values[key] = [round(stored[k]["value"] * r, 4) for r in (x["ratio"][k] if e["config"] != ref else [1, *stored[k]["pair"]])]
            n = m["counts"]
            out.append({"lib": name(e["library"], e["version"]), "rt": RUNTIME[e["runtime"]], "up": e["upcoming"], "v": values, "over": over, "runs": m["runs"], "stopped": m["brokeOff"], "noisy": x["noisyRounds"] if e["runId"] != base["runId"] else 0, "ran": x.get("ran", 0), "mix": mix(page, base, e, cell), "again": x.get("repeated", 0),
                        "server": known["library"] == e["library"] and known["server"] == base["basis"]["server"] and ("rejected" in x or e["runId"] in known["runs"]) and sums(m["counts"], "notSent") > 0,
                        "rel": [sums(n, "expected"), sums(n, "lost"), sums(n, "notSent"), sums(n, "notFinished"), sums(n, "duplicated"), None if {"runId": e["runId"], "library": e["library"]} in CFG["unreadableNotMeasured"] else sums(n, "undecryptable"), sums(n, "outOfOrder"), sums(n, "downloadFailed", "mediaMissing", "mediaUnfinished"), sums(n, "wrongPayload", "wrongHash", "unexpectedReceiver")]})
        gap = max((e["sizes"][cell]["referenceGap"] or [1])[0] for e in listed)
        sizes.append({"n": CFG["cells"][cell]["n"], "ref": f"{name(now[ref]['library'], now[ref]['version'])} {RUNTIME[now[ref]['runtime']]}", "rounds": base["rounds"], "noisy": now[ref]["sizes"][cell]["noisyRounds"], "margin": max(15, math.ceil(100 * gap - 100)), "cpus": sorted({c for e in listed for c in e["cpus"]}), "rows": out})
    versions = {}
    for e in listed:
        v = versions.setdefault((e["library"], e["version"], e["runId"]), {"lib": name(e["library"], e["version"]).split(" ")[0], "ver": name(e["library"], e["version"]).split(" ", 1)[1], "up": e["upcoming"] and e["version"].split("+")[-1][:7], "home": bench.PINS["libraries"].get(e["library"], {}).get("url", ""), "url": link(e["library"], e["version"]), "rts": [], "date": e["date"], "run": f"https://github.com/{CFG['repository']}/actions/runs/{e['runId']}"}); v["rts"].append(RUNTIME[e["runtime"]])
    return sizes, list(versions.values())


def build(page, out, example=False):
    """Fills site/index.html with the newest comparison and writes the site."""
    read = lambda p: open(f"{HERE}/site/{p}").read()
    sizes, versions = shown(page); last = max(rows(page, page["current"]).values(), key=lambda e: e["date"])
    data = {"updated": last["date"], "run": f"https://github.com/{CFG['repository']}/actions/runs/{last['runId']}", "example": example, "start": CFG["cells"][CFG["defaultCell"]]["n"], "sizes": sizes, "versions": versions}
    script = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"), allow_nan=False).replace("<", "\\u003c")
    html = read("index.html")
    for k, v in {"SYMBOL": read("brand/symbol.svg").strip(), "LOCKUP": read("brand/lockup.svg").strip(), "PT": script(json.loads(read("pt-BR.json"))), "DATA": script(data)}.items():
        if "{{" + k + "}}" not in html: raise Refused(f"site/index.html has no place for {k}")
        html = html.replace("{{" + k + "}}", v)
    shutil.rmtree(out, ignore_errors=True); os.makedirs(f"{out}/data"); shutil.copytree(f"{HERE}/site/fonts", f"{out}/fonts")
    open(f"{out}/index.html", "w").write(html)
    if not example: open(f"{out}/data/results.json", "w").write(json.dumps(page, separators=(",", ":"), allow_nan=False))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--look", action="store_true"); p.add_argument("--rebuild", action="store_true"); p.add_argument("--gather"); p.add_argument("--runner", default=CFG["runners"]["default"]); p.add_argument("--libraries", type=bench.choice, default="all"); p.add_argument("--rounds", type=int); p.add_argument("--results"); p.add_argument("--out"); p.add_argument("--expected", type=json.loads)
    p.add_argument("--run-id", type=int); p.add_argument("--previous"); p.add_argument("--new-page", action="store_true"); p.add_argument("--date", default=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"))
    a = p.parse_args(); saved = f"{HERE}/site/saved-results.json"; summary = os.environ.get("GITHUB_STEP_SUMMARY")
    def say(text):
        print(text)
        if summary: open(summary, "a").write(text + "\n")
    try:
        source = (saved if os.path.exists(saved) else None) if a.new_page else a.previous or CFG["site"] + "/data/results.json"; old = previous(source) if source else None
        if a.gather: return gather(a.gather, a.run_id, a.libraries, old) if old else None
        if a.rebuild:
            if not old: raise Refused("there are no published results")
            build(old, a.out); return say("Built the page again from the published results. Nothing was measured and no result changed.")
        if a.look: return say(look(old, a.libraries, a.runner, a.rounds))
        rounds, jobs, more = bench.load(a.results), a.expected, {}; known = old and old["sets"].get(set_id(bench.basis(a.runner)))
        if a.libraries and known:
            rounds = [r for r in rounds if r["libraries"] == a.libraries and r["cell"] in bench.ready() and not any("diagnose" in x for x in r["runs"])]
            if {(j["cell"], j["round"]) for j in jobs} - {(r["cell"], r["round"]) for r in rounds}: raise Refused("the run is not complete: a round is missing")
            rounds, ran = choose(old["runs"][str(known["runId"])], rounds, a.libraries); jobs = [{"cell": r["cell"], "round": r["round"]} for r in rounds]; more = {"count": known["rounds"], "ran": ran}
            say("Rounds that count, of those that ran: " + "; ".join(f"{CFG['cells'][c]['n']} connections: {sum(r['cell'] == c for r in rounds)} of {n}" for c, n in ran.items()) + ".")
        elif not jobs: raise Refused("\"add\" is only for some libraries beside published results")
        elif a.libraries: rounds = [r for r in rounds if (r["cell"], r["round"]) in {(j["cell"], j["round"]) for j in jobs}]
        run = run_of(rounds, jobs, a.libraries, a.runner, a.run_id, a.date, **more); page = merge(old, run); PAGE(page, "page")
        if size(page) > MAX_BYTES: raise Refused("the page data is too large")
        build(page, a.out)
    except Flagged as e: say(f"**FLAGGED, not published:** {e}"); sys.exit(3)
    except (Refused, KeyError, TypeError, ValueError, IndexError) as e: say(f"**Refused, nothing is published:** {e if isinstance(e, Refused) else 'a result has another form'}"); sys.exit(1)
    left = sorted(need() - set(rows(page, run["id"])))
    say(f"Published: {', '.join(e['config'] for e in run['entries'] if not more or e['config'] != CFG['reference'])}." if not left else f"Kept, but not shown yet: {', '.join(e['config'] for e in run['entries'])}. All libraries have to run again because the basis changed. Still missing: {', '.join(left)}. The page keeps its last complete results.")


if __name__ == "__main__": main()
