"""Rounds with made-up numbers, for the tests and for looking at the page. They are never results.

  python3 tests/made_up.py DIR     writes an example page with a clear notice on it
"""
import os, sys

sys.dont_write_bytecode = True
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/harness"]
import bench, publish
REAL_ON_NPM, publish.on_npm = publish.on_npm, lambda *a: False  # no test asks npm

REF, RUNNER = bench.CFG["reference"], "ubuntu-24.04-arm"
LOAD = {p: {"stealCores": 0, "otherCores": 0} for p in bench.PHASES}
BASE = dict(groupP50=40, dmP50=10, dmP99=60, firstP50=600, cpuMixed=4, cpuDm=3, cpuGroup=1, cpuFirst=2, peakMB=400, idleMB=300, connectS=8)


def phase(overloaded=False, why=None, **counts):
    return {"overloaded": overloaded, "waitedS": 1, "lateStartMs": 0, "counts": {**dict.fromkeys(bench.COUNTS, 0), "planned": 10, "started": 10, "accepted": 10, "expected": 20, "received": 20, **counts}, "failedWhy": why or {}}


def round_(n, cell="conns-250", libs=None, factor=lambda config, at: 1 if config == REF else 0.5):
    runs = []
    for i, c in enumerate(bench.order(bench.configs(cell, libs), n, bench.references({"cell": cell}))):
        m = {k: round(BASE.get(k, 10) * factor(c, i), 4) for k in bench.METRICS}
        if bench.CFG["cells"][cell]["n"] < 100: m["dmP99"] = None  # too few messages, as in bench.clean
        runs.append({"config": c, "at": i, "status": "ok", "correct": True, "metrics": m, "phases": {p: phase() for p in bench.PHASES}, "load": LOAD, "serverLimited": [], "calibrationMs": 20})
    r = {"schema": 2, "cell": cell, "round": n, "pinned": True, "libraries": libs or "all", "basis": bench.basis(RUNNER), "commit": "0" * 40, "runnerImage": "ubuntu24 20261220.1", "machine": {"cpu": "Neoverse N2", "cores": 4}, "runs": runs}
    return {**r, "noise": bench.noise(r)}


def jobs(rounds=6): return [{"cell": c, "round": k, "need": 6, "minutes": 200} for c in bench.ready() for k in range(rounds)]
def everything(rounds=6, **kw): return [round_(j["round"], j["cell"], **kw) for j in jobs(rounds)]
def run(r, config): return next(x for x in r["runs"] if x["config"] == config)


def overload(r, config, name="group-32"):
    """One overloaded phase: no latency for it, but every message is still counted."""
    x = run(r, config); x["phases"][name] = phase(True, {"timeout": 2}, accepted=8, failed=2, received=15, notSent=2, notFinished=2, lost=1, lostAfterServer=1, outOfOrder=3)
    for k, p in bench.PHASE_OF.items():
        if p == name and k.endswith(("P50", "P99")): x["metrics"][k] = None


def lose(r, config):
    x = run(r, config); x["phases"]["dm"] = phase(received=19, lost=1, lostAfterServer=1); x["correct"] = False


def page(rounds, plan=None, old=None, run_id=1, date="2026-12-28T04:05Z", libs=None):
    p = publish.merge(old, publish.run_of(rounds, plan or jobs(), libs, RUNNER, run_id, date)); publish.PAGE(p, "page"); return p


def main(out):
    names = bench.configs("conns-250")
    def factor(c, at): return 1 + 0.02 * (at % 3) if c == REF else round(0.3 + 0.25 * (names.index(c) * 5 % 9) + 0.01 * (at % 4), 3)
    rounds = everything(6, factor=factor)
    for r in rounds:
        if r["cell"] == "conns-500":
            overload(r, "baileys-7.3.0-bun")
            if r["round"] == 0: overload(r, "whatsmeow", "mixed")
            if r["round"] in (1, 3): overload(r, REF, "dm")
        if r["cell"] == "conns-250" and r["round"] == 1: lose(r, "hypermeow")
        if r["cell"] == "conns-250" and r["round"] == 2: r["noise"] = [{"code": "stealCores", "config": "zapo-node", "value": 0.4}]
    one = everything(6, libs=["zapo"], factor=lambda c, at: 1.01 if c == REF else factor(c, at))
    publish.build(page(one, old=page(rounds), run_id=2, date="2026-12-30T16:20Z", libs=["zapo"]), out, example=True)


if __name__ == "__main__": main(sys.argv[1])
