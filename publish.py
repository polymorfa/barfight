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
Every size needs the number of rounds in bench.json, all on the processor named there. Every valid round that ran counts, whatever its result:
also those beyond that number, and those of earlier runs of the same commit.
When the basis changes, a new set begins. The page keeps the old one until every library has a result in the new one.

It copies only known fields, checks every value of the result against a strict description, and stops with an error
when anything is missing, unknown or too large. Then nothing is published and the page stays as it is.
"""
import argparse, datetime, functools, json, math, os, re, shutil, statistics, subprocess, sys, urllib.error, urllib.request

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
SIZE = fields(may=("own", "ran", "repeated", "rejected"), own=table(METRICS, many(number(), 4, 4)), rejected=whole(1, 1), ran=whole(1, 1000), repeated=whole(1, 1000), connections=whole(1, 10000), noisyRounds=whole(0, 64), referenceGap=GAP, ratio=table(METRICS, many(RATIO, 3, 3)), value=table(METRICS, number()),
              messages=fields(runs=COUNT, brokeOff=COUNT, overloaded=table(bench.PHASES, COUNT), counts=table(bench.COUNTS, COUNT)), phases=table(bench.PHASES, PHASE))
ENTRY = fields(may=("settings",), settings=many(text(r"[a-z-]{1,32}"), 1, 8), set=WORD12, config=one_of(*CONFIGS), library=one_of(*LIBRARIES), version=text(r"[0-9A-Za-z.+-]{1,64}"), runtime=one_of("node", "bun", "go", "rust"), upcoming=yes_no, adapter=WORD12, commit=text(r"[0-9a-f]{40}"),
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


def comparison(rounds, names):
    """One size of a run: ({config: result}, the reference, details)."""
    cell, ref = rounds[0]["cell"], CFG["reference"]
    for r in rounds:
        if sorted(x["config"] for x in r["runs"]) != sorted(names + [ref] * (bench.references(r) - 1)): raise Refused(f"round {r['round']} is not complete")
        if any(x["status"].startswith("server-") or x["status"] == "run-killed" for x in r["runs"]): raise Refused(f"round {r['round']}: a run failed for a reason outside the libraries")
        if len(bench.ref_runs(r)) != bench.references(r): raise Refused(f"round {r['round']}: the reference did not finish")
        if not all(bench.analyze.adds_up({**p["counts"], "failedWhy": p["failedWhy"]}) for x in r["runs"] for p in x["phases"].values()): raise Refused(f"round {r['round']}: the counts of messages do not add up")
    ratios = [bench.ratios(r) for r in rounds]
    for r, q in zip(rounds, ratios): q[ref] = {k: 1 for k in METRICS if whole_round(r, k)}
    results, gap = {}, bench.reference_gap(rounds); hidden = {c for c in names if "extra" in CFG["configs"][c]}  # measured beside the others, only for the report
    def add(parts, names): return {k: n for k in names if (n := sum(p.get(k, 0) for p in parts))}  # zeros are left out
    for c in names:
        if c in hidden: continue
        runs = [x for r in rounds for x in r["runs"] if x["config"] == c]; done = [x for x in runs if x["status"] == "ok"]
        series = {k: [q[c][k] for q in ratios if k in q.get(c, {})] for k in METRICS}; values = {k: [x["metrics"][k] for x in done if x["metrics"][k] is not None] for k in METRICS}
        results[c] = {"connections": CFG["cells"][cell]["n"], "noisyRounds": sum(bool(r["noise"]) for r in rounds), "referenceGap": gap and [round(x, 4) for x in gap],
                      "ratio": {k: [round(f(v), 4) for f in (statistics.median, min, max)] for k, v in series.items() if v}, "value": {k: round(statistics.median(v), 4) for k, v in values.items() if v},
                      "own": {k: [round(f(v), 4) for f in (statistics.median, min, max)] + [round(min(bench.half_range(v), 10), 4)] for k in METRICS if (v := [x["metrics"][k] for x in done if x["metrics"][k] is not None and not bench.overloaded(x, k)])},
                      "messages": {"runs": len(runs), "brokeOff": len(runs) - len(done), "overloaded": {n: k for n in bench.PHASES if (k := sum(n in bench.overloaded(x) for x in runs))}, "counts": add([p["counts"] for x in runs for p in x["phases"].values()], bench.COUNTS)},
                      "phases": {n: {"overloaded": sum(p["overloaded"] for p in x), "counts": add([p["counts"] for p in x], bench.COUNTS), "failedWhy": add([p["failedWhy"] for p in x], bench.REASONS)} for n in bench.PHASES if (x := [r["phases"][n] for r in runs if n in r["phases"]])}}
        both = {c} if set(names) >= need() else {c, ref}  # a library measured on its own also names the repeats of the reference beside it
        if n := sum(bool(x.get("repeated")) for r in rounds for x in r["runs"] if x["config"] in both): results[c]["repeated"] = n
        if CFG["configs"][c]["lib"] == CFG["serverRejections"]["library"] and rejected(runs): results[c]["rejected"] = 1
    reference = {}
    for k in METRICS:
        x = [v for r in rounds if (v := whole_round(r, k))]
        if 2 * len(x) > len(rounds): m = [a for a, _ in x]; far = [f for _, a in x for f in (a, 1 / a)]; reference[k] = {"value": round(statistics.median(m), 4), "rounds": [round(min(m), 4), round(max(m), 4)], "pair": [round(min(far), 4), round(max(far), 4)]}
    detail = [{"round": r["round"], "cpu": [cpu(r)], "noise": [{k: x[k] for k in ("code", "config", "value")} for x in r["noise"] if x["config"] not in hidden], "ratios": {c: {k: round(v, 4) for k, v in m.items()} for c, m in q.items() if c not in hidden},
               "runs": [{"config": x["config"], "status": x["status"], "correct": x["correct"], "overloaded": bench.overloaded(x), "metrics": {k: x["metrics"][k] for k in METRICS}} for x in r["runs"] if x["config"] not in hidden]} for r, q in zip(rounds, ratios)]
    return results, reference, detail


def cpu(r): return f"{r['machine']['cpu']}, {r['machine']['cores']} cores"


def choose(rounds, jobs, libs):
    """The rounds that count: all that ran on the right processor and that nothing outside the libraries stopped. More than needed is fine, less is not.
    Never a result decides. Returns them and {size: how many ran}."""
    plan = {j["cell"]: max(j["need"], CFG["rounds"]["publishMin"]) for j in jobs} if jobs else dict.fromkeys(bench.ready(), CFG["rounds"]["publishMin"]); names = bench.configs(bench.ready()[0], libs); out, ran, short = [], {}, []
    if set(plan) != set(bench.ready()): raise Refused("not every size is there")
    for cell, least in plan.items():
        mine = sorted((r for r in rounds if r["cell"] == cell and not r.get("part")), key=lambda r: r["round"]); ran[cell] = len(mine)
        if len({r["round"] for r in mine}) != len(mine): raise Refused("a round is there twice")
        if other := {r["machine"]["cpu"] for r in mine} - {CFG["processor"]}: raise Refused(f"a round ran on {', '.join(sorted(other))}. Only {CFG['processor']} is measured")
        x = [r for r in mine if bench.valid(r) and sorted(x["config"] for x in r["runs"]) == sorted(names + [CFG["reference"]] * (bench.references(r) - 1))]; out += x
        if len(x) < least: short.append(f"{CFG['cells'][cell]['n']} connections: {len(x)} of {least}")
    if short: raise Refused("more rounds are needed. " + "; ".join(short) + ". Start more rounds of these sizes from the same commit, then \"add\"")
    return out, ran


def gather(out, run_id, libs, old):
    """Fetches the rounds of all earlier runs of this commit since these libraries were last published. None is left out, so nobody can choose between them."""
    last = max((e["runId"] for e in old["history"] if e["library"] in libs), default=0)
    gh = lambda *c: subprocess.run(["gh", *c], check=True, capture_output=True, text=True).stdout; repo = CFG["repository"]
    runs = json.loads(gh("api", f"repos/{repo}/actions/workflows/benchmark.yml/runs?head_sha={os.environ['GITHUB_SHA']}&per_page=100"))
    if runs["total_count"] > 100: raise Refused("too many runs of this commit")
    for r in runs["workflow_runs"]:
        if not last < r["id"] < run_id: continue
        if r["status"] != "completed": raise Refused(f"run {r['id']} has not ended")
        files = json.loads(gh("api", f"repos/{repo}/actions/runs/{r['id']}/artifacts?per_page=100")); names = [x for x in files["artifacts"] if x["name"].startswith("round-")]
        if files["total_count"] > 100 or any(x["expired"] for x in names): raise Refused(f"rounds of run {r['id']} are not there any more. Start again with a new commit")
        if names: gh("run", "download", str(r["id"]), "-R", repo, "-p", "round-*", "-D", f"{out}/{r['id']}")
        print(f"run {r['id']}: {len(names)} rounds")


def run_of(rounds, jobs, libs, runner, run_id, date):
    """A whole run: all sizes, enough rounds of each, everything measured with the pinned basis. Something missing stops it. A size that got a second wave has more rounds than the others."""
    cells = bench.ready(); rounds, ran = choose(rounds, jobs, libs)
    want = bench.basis(runner)
    if any(r["basis"] != want for r in rounds): raise Refused("a round was measured with another workload, measuring code, test server or runner")
    if len({r["commit"] for r in rounds}) != 1: raise Refused("the rounds come from different commits")
    names = bench.configs(cells[0], libs); parts = {c: comparison([r for r in rounds if r["cell"] == c], names) for c in cells}; key = set_id(want)
    n = min(sum(r["cell"] == c for r in rounds) for c in cells)
    for c in cells:
        if ran[c] > sum(r["cell"] == c for r in rounds): parts[c] = ({k: {**x, "ran": ran[c]} for k, x in parts[c][0].items()}, *parts[c][1:])
    same = {"set": key, "commit": rounds[0]["commit"], "date": date, "runId": run_id, "runnerImages": sorted({r["runnerImage"] for r in rounds}), "cpus": sorted({cpu(r) for r in rounds}), "rounds": n}
    entries = [{**same, "config": c, "library": (x := CFG["configs"][c])["lib"], "version": version(x["lib"]), "runtime": x["runtime"], "upcoming": x.get("upcoming", False), **({"settings": x["opts"]} if x.get("opts") else {}), "adapter": adapter(x["runtime"]), "sizes": {s: parts[s][0][c] for s in cells}} for c in names if "extra" not in CFG["configs"][c]]
    return {"id": key, "entries": entries, "set": {"basis": want, "runId": run_id, "date": date, "rounds": n, "reference": {s: parts[s][1] for s in cells}}, "detail": {s: parts[s][2] for s in cells}}


KEPT = f"{HERE}/site/kept-results.json"


def kept(page, runner, file=KEPT):
    """The published results with the rows added that were measured in an earlier run and have not been published yet. They are made by run_of() like all others.
    Nothing is added once their set is on the page, or when the workload, the measuring code or the test server is not the same any more."""
    if not page or not os.path.exists(file): return page
    run = json.load(open(file)); return page if run["id"] in page["sets"] or run["id"] != set_id(bench.basis(runner)) else merge(page, run)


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


def reference(r, k):
    """The reference in one published round: the mean of its two runs. None when one of them was overloaded."""
    x = [z for z in r["runs"] if z["config"] == CFG["reference"]]
    if not x or any(z["status"] != "ok" or bench.PHASE_OF.get(k) in z["overloaded"] or not z["metrics"][k] for z in x): return None
    return statistics.geometric_mean([z["metrics"][k] for z in x])


def agrees(stored, old, new):
    """Stops a run of some libraries that cannot stand beside the published one: at every size its reference has to be like the published one."""
    T, off = CFG["tolerance"], []
    for cell, metrics in stored.items():
        for k in metrics:
            x, y = ([v for r in part[cell] if (v := reference(r, k)) is not None] for part in (old, new)); at = f"{bench.METRICS[k][0]} at {CFG['cells'][cell]['n']} connections"
            tol = T.get(k, T["default"])
            if len(x) < len(old[cell]) or bench.swings(x): continue  # the reference was at its limit there, so each library is shown with its own time and nothing is multiplied by this value
            if 2 * len(y) <= len(new[cell]): off.append(f"{at}: overloaded")
            elif not min(x) / tol <= (m := statistics.median(y)) <= max(x) * tol: off.append(f"{at}: {m:g}, expected {min(x) / tol:g} to {max(x) * tol:g}")
    if off: raise Flagged("the reference differs from the published one by more than allowed, so the machines or something else changed. " + "; ".join(sorted(off)))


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
        agrees(known["reference"], page["runs"][str(known["runId"])], run["detail"])
        entries = [e for e in entries if e["config"] != CFG["reference"]]  # the stored reference stays the one for all rows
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
    if key == old["current"]: return f"This run replaces only the rows of: {', '.join(libs)}. It is published only with at least {CFG['rounds']['publishMin']} rounds of each size on {CFG['processor']}, and if the reference agrees with the published one. All rounds of this commit count together."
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
    if x := bench.PINS["libraries"].get(library, {}).get("label"): short += f" {x}"
    return f"{next(v for k, v in SHOWN.items() if library.startswith(k))} {short}"


def link(library, v):
    """The page of this very version."""
    x = bench.PINS["libraries"].get(library, {}); url = x.get("url", "")
    if "+" in v: return f"{url}/commit/{v.split('+')[1]}"
    return {"npm": f"https://www.npmjs.com/package/{x.get('package')}/v/{v}", "crates.io": f"https://crates.io/crates/{x.get('package')}/{v}"}.get(x.get("source"), f"{url}/commit/{v.split('-')[-1]}")


def measured_in(e):
    """The run to link to. One that only published the rounds of an earlier run stands in bench.json beside the one that measured them."""
    return CFG["measuredIn"].get(str(e["runId"]), e["runId"])


def visible(page):
    """The entries for the page. "hidden" in bench.json names libraries that are measured and stay in the raw results, but are not on the page.
    "archived" names older versions, shown in a group of their own. One that is not measured any more keeps its last result of the set."""
    now = rows(page, page["current"]); old = {e["config"]: e for e in page["history"] if e["set"] == page["current"] and e["library"] in CFG["archived"]}
    return [e for e in {**old, **now}.values() if e["library"] not in CFG["hidden"]]


def pair(entries):
    """The two libraries that are chosen when the page opens, from "opening" in bench.json: names of configurations, or "newest" for the newest Baileys on Node that is not archived. A release is newer than its builds, and a build newer than a release candidate."""
    def age(e):
        v, _, candidate = e["version"].split("+")[0].partition("-"); build = bench.PINS["libraries"].get(e["library"], {}).get("build")
        return [int(n) for n in v.split(".")], not candidate, build is None, build or 0
    newest = max((e for e in entries if e["runtime"] == "node" and e["library"].startswith("baileys") and e["config"] not in CFG["opening"]), key=lambda e: (e["library"] not in CFG["archived"], age(e)))
    return [[name(e["library"], e["version"]), RUNTIME[e["runtime"]]] for e in (newest if c == "newest" else next(e for e in entries if e["config"] == c) for c in CFG["opening"])]


@functools.lru_cache
def on_npm(package, version):
    """Whether npm has this version. Any answer but yes or no stops the page."""
    try:
        with urllib.request.urlopen(f"https://registry.npmjs.org/{package}/{version}", timeout=20) as r: return json.load(r)["version"] == version
    except urllib.error.HTTPError as e:
        if e.code == 404: return False
        raise Refused(f"npm answered {e.code}")
    except OSError: raise Refused("npm can't be reached")


def marked(e):
    """Whether the page marks a result as unreleased. A numbered build always is, the build of the version itself until npm has that version."""
    x = bench.PINS["libraries"].get(e["library"], {}); return e["upcoming"] and ("build" in x or not on_npm(x["package"], x["version"]))


def shown(page):
    """The sizes and versions for the page. Machines differ from round to round, so a value is the reference of the set times the ratio to it inside the rounds;
    the range is the lowest and highest ratio. Where the reference was overloaded in a round, or its rounds swing (bench.swings), the value of every library is the median of its own runs. A phase that was overloaded in half of the runs or more has no value."""
    base, known = page["sets"][page["current"]], CFG["serverRejections"]; ref, now = CFG["reference"], rows(page, page["current"]); seen = visible(page); sums = lambda c, *k: sum(c.get(x, 0) for x in k)
    listed = sorted(seen, key=lambda e: ([e["library"].startswith(k) for k in SHOWN].index(True), list(CFG["configs"]).index(e["config"]))); sizes = []
    for cell in sorted(base["reference"], key=lambda c: CFG["cells"][c]["n"]):
        stored, out = base["reference"][cell], []
        for e in listed:
            x = e["sizes"][cell]; values, over, own, m = {}, {}, {}, x["messages"]; busy_ref = now[ref]["sizes"][cell]["messages"]["overloaded"]
            for k, key in KEYS.items():
                busy = m["overloaded"].get(bench.PHASE_OF.get(k), 0)
                if k not in stored and not busy_ref.get(bench.PHASE_OF.get(k)): continue  # not measured at this size
                if busy: over[key] = busy
                if "own" in x and (busy_ref.get(bench.PHASE_OF.get(k)) or k in stored and bench.swings(stored[k]["rounds"])):  # a ratio to a reference at its limit says nothing, so every library is shown with what was measured
                    if k in x["own"] and 2 * busy < m["runs"]: values[key] = x["own"][k][:3]; own[key] = x["own"][k][3]
                    continue
                if k in stored and k in x["ratio"] and 2 * busy < m["runs"]: values[key] = [round(stored[k]["value"] * r, 4) for r in (x["ratio"][k] if e["config"] != ref else [1, *stored[k]["pair"]] if CFG["cells"][cell].get("references", 2) > 1 else [1, *(v / stored[k]["value"] for v in stored[k]["rounds"])])]  # where it runs once per round, its range is the one between the rounds
            n = m["counts"]
            out.append({"lib": name(e["library"], e["version"]), "rt": RUNTIME[e["runtime"]], "up": marked(e), "src": e["upcoming"], "v": values, "over": over, "own": own, "runs": m["runs"], "sent": sums(m["counts"], "accepted"), "got": sums(m["counts"], "received"), "n": len(d[cell]) if (d := page["runs"].get(str(e["runId"]))) else m["runs"], "old": e["library"] in CFG["archived"], "stopped": m["brokeOff"], "noisy": x["noisyRounds"] if e["runId"] != base["runId"] else 0, "ran": x.get("ran", 0), "again": x.get("repeated", 0),
                        "server": known["library"] == e["library"] and known["server"] == base["basis"]["server"] and ("rejected" in x or e["runId"] in known["runs"]) and sums(m["counts"], "notSent") > 0,
                        "rel": [sums(n, "expected"), sums(n, "lost"), sums(n, "notSent"), sums(n, "notFinished"), sums(n, "duplicated"), None if {"runId": e["runId"], "library": e["library"]} in CFG["unreadableNotMeasured"] else sums(n, "undecryptable"), sums(n, "outOfOrder"), sums(n, "downloadFailed", "mediaMissing", "mediaUnfinished"), sums(n, "wrongPayload", "wrongHash", "unexpectedReceiver")]})
        gap = max((e["sizes"][cell]["referenceGap"] or [1])[0] for e in listed)
        sizes.append({"n": CFG["cells"][cell]["n"], "ref": f"{name(now[ref]['library'], now[ref]['version'])} {RUNTIME[now[ref]['runtime']]}", "rounds": len(page["runs"][str(now[ref]["runId"])][cell]), "noisy": now[ref]["sizes"][cell]["noisyRounds"], "margin": max(15, math.ceil(100 * gap - 100)), "cpus": sorted({c for e in listed for c in e["cpus"]}), "rows": out})
    versions = {}
    for e in listed:
        v = versions.setdefault((e["library"], e["version"], e["runId"], *e.get("settings", [])), {"lib": name(e["library"], e["version"]).split(" ")[0], "ver": name(e["library"], e["version"]).split(" ", 1)[1], "up": marked(e) and e["version"].split("+")[-1][:7], "old": e["library"] in CFG["archived"], "home": bench.PINS["libraries"].get(e["library"], {}).get("url", ""), "url": link(e["library"], e["version"]), "rts": [], "set": bench.CFG["settings"].get(bench.PINS["libraries"].get(e["library"], {}).get("package"), []) + e.get("settings", []) + ["no-native-module"] * (e["library"] == "zapo" and "native-module" not in e.get("settings", [])), "date": e["date"], "run": f"https://github.com/{CFG['repository']}/actions/runs/{measured_in(e)}"}); v["rts"].append(RUNTIME[e["runtime"]])
    return sizes, list(versions.values())


def build(page, out, example=False):
    """Fills site/index.html with the newest comparison and writes the site."""
    read = lambda p: open(f"{HERE}/site/{p}").read()
    sizes, versions = shown(page); seen = visible(page); last = max(seen, key=lambda e: e["date"])
    data = {"updated": last["date"], "run": f"https://github.com/{CFG['repository']}/actions/runs/{measured_in(last)}", "example": example, "start": CFG["cells"][CFG["defaultCell"]]["n"], "pair": pair(seen), "sizes": sizes, "versions": versions}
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
        old = kept(old, a.runner)
        if a.look: return say(look(old, a.libraries, a.runner, a.rounds))
        rounds, jobs = bench.load(a.results), a.expected
        rounds = [r for r in rounds if r["libraries"] == (a.libraries or "all") and r["cell"] in bench.ready() and not r.get("part") and not any("diagnose" in x for x in r["runs"])]
        if not jobs and not a.libraries: raise Refused("\"add\" is only for some libraries")
        run = run_of(rounds, jobs, a.libraries, a.runner, a.run_id, a.date); page = merge(old, run); PAGE(page, "page")
        if size(page) > MAX_BYTES: raise Refused("the page data is too large")
        build(page, a.out)
    except Flagged as e: say(f"**FLAGGED, not published:** {e}"); sys.exit(3)
    except (Refused, KeyError, TypeError, ValueError, IndexError) as e: say(f"**Refused, nothing is published:** {e if isinstance(e, Refused) else 'a result has another form'}"); sys.exit(1)
    left = sorted(need() - set(rows(page, run["id"])))
    say(f"Published: {', '.join(e['config'] for e in run['entries'] if a.libraries is None or e['config'] != CFG['reference'])}." if not left else f"Kept, but not shown yet: {', '.join(e['config'] for e in run['entries'])}. All libraries have to run again because the basis changed. Still missing: {', '.join(left)}. The page keeps its last complete results.")


if __name__ == "__main__": main()
