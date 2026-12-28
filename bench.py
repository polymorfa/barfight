#!/usr/bin/env python3
"""Plans, runs and reports the benchmark. Needs Python 3.10+ and Docker, nothing else.

  bench.py check                                   pins, settings and workflow agree with each other
  bench.py plan --runner L --cell C --rounds N     prints the job matrix (GitHub outputs)
  bench.py build                                   builds the image with all clients
  bench.py round --cell main --round 0 --out DIR   one complete round: every library once, the reference twice
  bench.py report DIR                              ratios inside each round, then median and spread over the rounds

`round` needs the local image `test-server`. Clients share its network, which has no interface but loopback.
"""
import argparse, glob, json, math, os, re, statistics, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(f"{HERE}/bench.json"))
PINS = json.load(open(f"{HERE}/versions.json"))
SERVER, IMAGE = "test-server", f"{CFG['name']}-clients"
STATUS = ("ok", "timeout", "client-died", "outside-host", "out-of-memory", "server-error", "server-stalled", "run-killed")
FAULTS = ("lost", "duplicated", "undecryptable", "outOfOrder", "wrongPayload", "wrongHash", "mediaMissing")
METRICS = {  # key: (title, unit, digits)
    "dmP50": ("Direct p50", "ms", 2), "dmP99": ("Direct p99", "ms", 1), "groupP50": ("Group of 32 p50", "ms", 2), "groupP99": ("Group of 32 p99", "ms", 1),
    "firstP50": ("First to new group of 256, p50", "ms", 0), "cpuMixed": ("CPU per message, mixed", "ms", 2), "cpuDm": ("CPU per message, direct", "ms", 2),
    "cpuGroup": ("CPU per message, group", "ms", 3), "peakMB": ("Peak memory", "MB", 0), "connectS": ("Connect all", "s", 1)}


def docker(*a, **k): return subprocess.run(["docker", *a], text=True, **k)


# ---- plan -------------------------------------------------------------------
def configs(cell):
    want = CFG["cells"][cell]["configs"]
    return [c for c in (CFG["configs"] if want == "all" else want) if "notReady" not in CFG["configs"][c]]


def order(names, r):
    """Every round starts at another library and every second one runs backwards. The reference runs twice, half a round apart."""
    first = names[r * 4 % len(names)]; names = names[::-1] if r % 2 else names
    k = names.index(first); names = names[k:] + names[:k]
    at = names.index(CFG["reference"]); half = (len(names) + 1) // 2
    names.insert(at + half if at + half <= len(names) else at - half + 1, CFG["reference"])
    return names


def plan(a):
    if a.runner not in CFG["runners"]["allowed"]: sys.exit("refused: not a standard runner label")
    if a.cell not in CFG["cells"]: sys.exit("refused: unknown cell")
    if "notReady" in CFG["cells"][a.cell]: sys.exit(f"cell {a.cell} is not ready: {CFG['cells'][a.cell]['notReady']}")
    if not 1 <= a.rounds <= CFG["rounds"]["max"]: sys.exit(f"refused: 1 to {CFG['rounds']['max']} rounds")
    out = {"runner": a.runner, "cell": a.cell, "parallel": CFG["rounds"]["maxParallel"], "rounds": json.dumps([a.first * a.rounds + k for k in range(a.rounds)]),
           "minutes": min(350, math.ceil((len(configs(a.cell)) + 1) * CFG["cells"][a.cell]["runTimeoutMinutes"] + 20))}
    text = "".join(f"{k}={v}\n" for k, v in out.items()); print(text, end="")
    if os.environ.get("GITHUB_OUTPUT"): open(os.environ["GITHUB_OUTPUT"], "a").write(text)


# ---- run --------------------------------------------------------------------
def build(a):
    args = [x for k, v in PINS["images"].items() for x in ("--build-arg", f"{k}={v}")]
    sys.exit(docker("build", *args, "-t", IMAGE, HERE).returncode)


def number(v): return round(v, 4) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def clean(r):
    """Only known numbers and words leave the container; whatever else a client printed is dropped."""
    def get(*path):
        v = r
        for k in path: v = v.get(k) if isinstance(v, dict) else None
        return v
    p = lambda phase, *k: number(get("phases", phase, *k))
    ms = get("connect", "wallMs")
    out = {"status": r.get("status") if r.get("status") in STATUS else "client-died", "correct": r.get("correct") is True,
           "metrics": {"dmP50": p("dm", "latency", "p50"), "dmP99": p("dm", "latency", "p99"), "groupP50": p("group-32", "latency", "p50"), "groupP99": p("group-32", "latency", "p99"), "firstP50": p("first-256", "latency", "p50"),
                       "cpuMixed": p("mixed", "cpuMsPerMessage"), "cpuDm": p("dm", "cpuMsPerMessage"), "cpuGroup": p("group-32", "cpuMsPerMessage"), "peakMB": number(r.get("peakMB")), "connectS": number(ms / 1000) if number(ms) else None},
           "faults": {k: sum(int(number(c.get(k)) or 0) for c in (r.get("correctness") or {}).values()) for k in FAULTS}, "expected": sum(int(number(c.get("expected")) or 0) for c in (r.get("correctness") or {}).values()),
           "retries": number(r.get("retries")), "leaveAttempts": number(r.get("leaveAttempts")), "idleMB": number(r.get("idleMB")), "peakRssMB": number(r.get("peakRssMB")), "swapMB": number(r.get("swapMB")),
           "calibrationMs": number(r.get("calibrationMs")), "wallS": number(r.get("wallS")), "probeMaxMs": number(get("watchdog", "maxMs")), "serverLimited": [x for x in r.get("serverLimited") or [] if x in ("probe", "mixed", "dm", "group-32", "first-256")]}
    keep = ("clientCores", "serverCores", "harnessCores", "irqCores", "stealCores", "otherCores", "longestBlockMs", "peakMB", "deliveries")
    out["load"] = {name: {k: p(name, k) for k in keep} for name in ("mixed", "dm", "group-32", "first-256")}
    return out


def one(key, cell, a):
    """Starts a fresh test server and one client container that shares its loopback, and removes both."""
    names = ("bench-server", "bench-client"); docker("rm", "-f", *names, capture_output=True)
    hard = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--ulimit", "nofile=65536:65536", "--pids-limit", "4096"]
    pin = CFG["cpus"] if a.pin else None
    spec = {**CFG["configs"][key], "n": CFG["cells"][cell]["n"]}
    try:
        s = docker("run", "-d", "--name", names[0], "--network", "none", "--dns", "192.0.2.1", "--log-driver", "none", *hard, *(["--cpuset-cpus", pin["harness"]] if pin else []), SERVER, capture_output=True)
        if s.returncode: return {"status": "server-error"}  # its message could name the image, so it is not printed
        cmd = ["run", "--name", names[1], "--network", f"container:{names[0]}", "--log-driver", "none", "--tmpfs", "/work:size=3g,mode=1777", "--tmpfs", "/tmp:size=64m", *hard, IMAGE, json.dumps(spec)]
        if pin: cmd += ["--harness-cpus", pin["harness"], "--client-cpus", pin["client"]]
        try: c = docker(*cmd, stdout=subprocess.PIPE, stderr=None if a.explain else subprocess.DEVNULL, timeout=CFG["cells"][cell]["runTimeoutMinutes"] * 60)
        except subprocess.TimeoutExpired: return {"status": "run-killed"}
        try: return json.loads(c.stdout.strip().split("\n")[-1])
        except ValueError:
            oom = docker("inspect", "-f", "{{.State.OOMKilled}}", names[1], capture_output=True).stdout.strip() == "true"
            return {"status": "out-of-memory" if oom else "run-killed" if c.returncode == 137 else "client-died"}
    finally: docker("rm", "-f", *names, capture_output=True)


def machine():
    f = {l.split(":")[0].strip(): l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if ":" in l}
    part = {"0xd49": "Neoverse N2", "0xd0c": "Neoverse N1", "0xd40": "Neoverse V1", "0xd4f": "Neoverse V2"}.get(f.get("CPU part"), f"arm part {f.get('CPU part')}")
    mem = int(open("/proc/meminfo").readline().split()[1]) / 1048576
    return {"cpu": f.get("model name") or part, "cores": os.cpu_count(), "memoryGB": round(mem, 1), "arch": os.uname().machine, "kernel": os.uname().release}


def round_(a):
    if a.cell not in CFG["cells"] or "notReady" in CFG["cells"][a.cell]: sys.exit("this cell cannot run")
    names = order(configs(a.cell), a.round); os.makedirs(a.out, exist_ok=True); path = f"{a.out}/{a.cell}-{a.round}.json"
    res = json.load(open(path)) if a.resume and os.path.exists(path) else {"schema": 1, "cell": a.cell, "round": a.round, "pinned": a.pin, "machine": machine(), "runs": []}
    for at, key in list(enumerate(names))[len(res["runs"]):][: a.max or None]:
        r = one(key, a.cell, a)
        if a.explain: json.dump(r, open(f"{a.out}/raw-{a.cell}-{a.round}-{at}-{key}.json", "w"), indent=1)
        c = clean(r); res["runs"].append({"config": key, "at": at, **c}); json.dump(res, open(path, "w"), indent=1)
        m = c["metrics"]; bad = {k: v for k, v in c["faults"].items() if v}
        print(f"{at + 1:>2}/{len(names)} {key:<24} {c['status'] if c['status'] != 'ok' else 'ok' if c['correct'] else 'WRONG'} {bad or ''} dm {m['dmP50']} group {m['groupP50']} first {m['firstP50']} cpu {m['cpuMixed']} peak {m['peakMB']} {c['wallS']} s", flush=True)
        if a.explain and r.get("why"): print("   ", r["why"][:600], flush=True)
    if len(res["runs"]) == len(names): res["noise"] = noise(res); json.dump(res, open(path, "w"), indent=1); print("noise:", "; ".join(map(words, res["noise"])) or "none")


# ---- judge ------------------------------------------------------------------
def ref_runs(res): return [r for r in res["runs"] if r["config"] == CFG["reference"] and r["status"] == "ok"]


def noise(res):
    """Reasons why a round is marked noisy, as {code, config, value}. The limits are in bench.json and were set before the first round."""
    lim, why = CFG["noise"], []
    add = lambda code, config=None, value=None: why.append({"code": code, "config": config, "value": value and round(value, 2)})
    for r in res["runs"]:
        for k in ("stealCores", "otherCores"):
            top = max((x[k] or 0) for x in r["load"].values())
            if top > lim[k]: add(k, r["config"], top)
        if r["serverLimited"]: add("serverBusy", r["config"])
        if r["status"].startswith("server-"): add("serverFault", r["config"])
    cal = [r["calibrationMs"] for r in res["runs"] if r["calibrationMs"]]
    if cal and max(cal) / min(cal) > lim["calibrationSpread"]: add("coreSpeed", value=max(cal) / min(cal))
    refs = ref_runs(res)
    if len(refs) < 2: add("referenceMissing")
    else:
        for k, limit in (("cpuMixed", lim["referenceCpu"]), ("dmP50", lim["referenceLatency"]), ("groupP50", lim["referenceLatency"])):
            x = sorted(r["metrics"][k] for r in refs)
            if x[1] / x[0] > limit: add("reference:" + k, value=x[1] / x[0])
    return why


def words(x):
    """One reason of noise() in words."""
    text = {"stealCores": "the host gave {v} cores to others", "otherCores": "other programs used {v} cores", "serverBusy": "the test server was busy", "serverFault": "the test server failed", "coreSpeed": "the speed of a core varied by a factor of {v}",
            "referenceMissing": "the reference did not finish twice", **{f"reference:{k}": f"the two reference runs differ by a factor of {{v}} in \"{METRICS[k][0]}\"" for k in METRICS}}[x["code"]].format(v=x["value"])
    return f"{x['config']}: {text}" if x["config"] else text


def ratios(res):
    """{config: {metric: value / mean of the reference runs of the same round}}"""
    refs, out = ref_runs(res), {}
    if not refs: return {}
    base = {k: statistics.geometric_mean([r["metrics"][k] for r in refs]) for k in METRICS}
    for r in res["runs"]:
        if r["status"] == "ok" and r["config"] != CFG["reference"]: out[r["config"]] = {k: r["metrics"][k] / base[k] for k in METRICS if r["metrics"][k] is not None}
    return out


def spread(v, digits=2):
    if not v: return "–"
    f = lambda x: f"{x:,.{digits}f}"
    return f(statistics.median(v)) + (f" ({f(min(v))}–{f(max(v))})" if len(v) > 1 else "")


def table(rounds, names):
    rs = [ratios(r) for r in rounds]
    out = ["| | " + " | ".join(t for t, _, _ in METRICS.values()) + " |", "|---|" + "---|" * len(METRICS)]
    for c in names:
        out.append(f"| {c} | " + " | ".join("1" if c == CFG["reference"] else spread([r[c][k] for r in rs if k in r.get(c, {})]) for k in METRICS) + " |")
    return out


def load(d):
    rounds = [json.load(open(f)) for f in sorted(glob.glob(f"{d}/**/*.json", recursive=True)) if not os.path.basename(f).startswith("raw-")]
    return sorted((r for r in rounds if r.get("schema") == 1 and "noise" in r), key=lambda r: r["round"])


def reference_gap(rounds):
    """How far the two reference runs of a round lie apart, as (median, highest) factor over rounds and main metrics."""
    x = [max(p) / min(p) for q in rounds if len(ref_runs(q)) == 2 for k in ("cpuMixed", "dmP50", "groupP50", "peakMB") for p in [[r["metrics"][k] for r in ref_runs(q)]]]
    return (statistics.median(x), max(x)) if x else None


def report(a):
    rounds = load(a.dir)
    if not rounds: sys.exit("no complete rounds")
    text, ref = [f"# {CFG['name']}: {CFG['subtitle']}", ""], CFG["reference"]
    for cell in sorted({r["cell"] for r in rounds}):
        rs = sorted((r for r in rounds if r["cell"] == cell), key=lambda r: r["round"]); names = configs(cell); quiet = [r for r in rs if not r["noise"]]
        text += [f"## {CFG['cells'][cell]['n']} connections", "", f"{len(rs)} complete rounds, {len(rs) - len(quiet)} of them marked noisy. Machines: " + ", ".join(sorted({r['machine']['cpu'] + ' x' + str(r['machine']['cores']) for r in rs})) + ".", "",
                 f"**Compared with {ref} in the same round.** Below 1 is less time, CPU or memory. Median over all rounds, lowest and highest in brackets.", "", *table(rs, names), ""]
        if quiet and len(quiet) < len(rs): text += ["The same, from the quiet rounds only:", "", *table(quiet, names), ""]
        text += ["**Messages**, all rounds together:", "", "| | Runs | Not finished | Expected | " + " | ".join(("Lost", "Doubled", "Unreadable", "Out of order", "Wrong content")) + " |", "|---|" + "---|" * 8]
        for c in names:
            x = [r for q in rs for r in q["runs"] if r["config"] == c]; f = lambda *k: sum(r["faults"][q] for r in x for q in k); bad = [r["status"] for r in x if r["status"] != "ok"]
            text.append(f"| {c} | {len(x)} | {', '.join(bad) or 0} | {sum(r['expected'] for r in x):,} | {f('lost')} | {f('duplicated')} | {f('undecryptable')} | {f('outOfOrder')} | {f('wrongPayload', 'wrongHash', 'mediaMissing')} |")
        text += ["", "<details><summary>Absolute values. They depend on the machine of each job; compare the ratios instead.</summary>", "", "| | " + " | ".join(f"{t}, {u}" for t, u, _ in METRICS.values()) + " |", "|---|" + "---|" * len(METRICS)]
        for c in names:
            x = [r["metrics"] for q in rs for r in q["runs"] if r["config"] == c and r["status"] == "ok"]
            text.append(f"| {c} | " + " | ".join(spread([m[k] for m in x if m[k] is not None], d) for k, (_, _, d) in METRICS.items()) + " |")
        gap = reference_gap(rs)
        text += ["", "</details>", "", f"The reference runs twice in each round. Its two runs differ by {100 * gap[0] - 100:.0f} % in the median (highest {100 * gap[1] - 100:.0f} %); smaller differences between libraries mean nothing." if gap else "", ""]
        text += [f"- round {r['round']}: {'; '.join(map(words, r['noise'][:4]))}" + (f" and {len(r['noise']) - 4} more" if len(r["noise"]) > 4 else "") for r in rs if r["noise"]] + [""]
    text = "\n".join(text); print(text)
    if a.out: open(a.out, "w").write(text)


# ---- check ------------------------------------------------------------------
def check(a):
    """Everything that must agree with versions.json and bench.json. Fails loudly."""
    bad, read = [], lambda p: open(f"{HERE}/{p}").read()
    for name, x in PINS["libraries"].items():
        if x["source"] == "npm":
            d = f"clients/node/libs/{name}"; lock = json.loads(read(f"{d}/package-lock.json"))["packages"]
            if json.loads(read(f"{d}/package.json"))["dependencies"] != {x["package"]: x["version"]} or lock[f"node_modules/{x['package']}"]["version"] != x["version"]: bad.append(f"{name}: package files")
            if any(k and "integrity" not in v for k, v in lock.items()): bad.append(f"{name}: a package without checksum")
        elif x["source"] == "go" and f"\t{x['package']} {x['version']}\n" not in read(f"clients/go/{name}.mod"): bad.append(f"{name}: go.mod")
        elif x["source"] == "crates.io" and (f'{x["package"]} = "={x["version"]}"' not in read("clients/rust/Cargo.toml") or f'name = "{x["package"]}"\nversion = "{x["version"]}"' not in read("clients/rust/Cargo.lock")): bad.append(f"{name}: cargo files")
    bad += [f"{k}: image without digest" for k, v in PINS["images"].items() if "@sha256:" not in v]
    bad += [f"{k}: unknown library" for k, c in CFG["configs"].items() if c["lib"] not in PINS["libraries"] and "notReady" not in c]
    for f in glob.glob(f"{HERE}/.github/workflows/*"):
        y = open(f).read(); on = re.search(r"^on:\n((?:[ #].*\n|\n)+)", y, re.M).group(1)
        if set(re.findall(r"^  (\w+):", on, re.M)) - {"workflow_dispatch", "schedule"}: bad.append(f"{f}: trigger")
        if any(not re.search(r"@[0-9a-f]{40}( |$)", u) for u in re.findall(r"uses: (.*)", y)): bad.append(f"{f}: action without commit")
        jobs = y.split("\njobs:\n")[1]
        if jobs.count("runs-on:") != jobs.count("timeout-minutes:"): bad.append(f"{f}: job without timeout")
        if re.findall(r"^permissions:.*\n(?:  .*\n)+", y, re.M) != ["permissions:\n  contents: read\n"]: bad.append(f"{f}: permissions")
        for name, job in re.findall(r"^  (\w+):\n((?:    .*\n|\n|  #.*\n)*)", jobs + "\n", re.M):  # only the job that deploys the page may write, and it has no code, no secret and no server
            if name == "deploy" and (re.findall(r"^    permissions:\n((?:      .*\n)+)", job, re.M) != ["      pages: write\n      id-token: write\n"] or "run:" in job or "secrets." in job or job.count("uses:") != 1): bad.append(f"{f}: deploy job")
            if name != "deploy" and "permissions:" in job: bad.append(f"{f}: {name} has permissions of its own")
            if name != "round" and "secrets." in job: bad.append(f"{f}: {name} reads a secret")
        for r in re.findall(r"runs-on: (.*)", jobs):
            if r not in CFG["runners"]["allowed"] and r != "${{ needs.plan.outputs.runner }}": bad.append(f"{f}: runner {r}")
        if json.dumps(CFG["runners"]["allowed"], separators=(",", ":")) not in y: bad.append(f"{f}: runner list differs from bench.json")
    print("\n".join(bad) or "ok"); sys.exit(bool(bad))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(required=True)
    q = s.add_parser("check"); q.set_defaults(f=check)
    q = s.add_parser("plan"); q.set_defaults(f=plan); q.add_argument("--runner", default=CFG["runners"]["default"]); q.add_argument("--cell", default="main"); q.add_argument("--rounds", type=int, default=CFG["rounds"]["default"]); q.add_argument("--first", type=int, default=0, help="number of this run, so that later runs go on with the rotation")
    q = s.add_parser("build"); q.set_defaults(f=build)
    q = s.add_parser("round"); q.set_defaults(f=round_); q.add_argument("--cell", default="main"); q.add_argument("--round", type=int, default=0); q.add_argument("--out", default="out"); q.add_argument("--no-pin", dest="pin", action="store_false"); q.add_argument("--resume", action="store_true", help="go on with a round that was stopped"); q.add_argument("--max", type=int, default=0, help="stop after so many runs"); q.add_argument("--explain", action="store_true", help="keep raw results and print errors; for your own machine only")
    q = s.add_parser("report"); q.set_defaults(f=report); q.add_argument("dir"); q.add_argument("--out")
    a = p.parse_args(); a.f(a)
