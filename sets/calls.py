#!/usr/bin/env python3
"""Voice calls: both ends of 1, 5 or 10 calls in one process, with a workload, a test server image and tables of their own. Nothing here is on the results page.
usage: calls.py build|server|round|report ..."""
import argparse, glob, json, os, re, statistics, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import bench
from bench import docker, number, sha

SET = json.load(open(f"{HERE}/calls/calls.json")); NAMES = ("bench-server", "bench-client"); NETWORK = "bench-calls"
NUMBERS = ("calibrationMs", "wallS", "wallMs", "cpuMsPerCallSecond", "clientCores", "serverCores", "harnessCores", "stealCores", "irqCores", "otherCores", "idleMB", "peakMB", "setupMs", "setupCpuMs", "refused")
RATIOS = {"cpuMsPerCallSecond": "CPU per second and call", "peakMB": "Peak memory", "setupMs": "Set up all calls", "firstAudioMs": "First audio", "delayP50Ms": "Delay p50", "delayP99Ms": "Delay p99"}
AUDIO, SIDE = ("delayP50Ms", "delayP99Ms", "firstAudioMs", "missing", "offered", "lateFeed"), ("offered", "submitted", "verified", "repeated", "lateFeed", "firstAudioMs", "ordered", "wrongSide", "silent")


def pin():
    """The calls need another image of the test server than the messages. Only this process looks at that pin."""
    if not SET["server"]: sys.exit("refused: there is no test server with calls yet")
    bench.CFG["server"] = {**bench.CFG["server"], **SET["server"]}
    bench.CFG["reference"] = SET["reference"]  # bench.order() runs it twice


def basis(runner):
    files = sorted(f for f in glob.glob(f"{HERE}/calls/**/*", recursive=True) if os.path.isfile(f) and "/target/" not in f and "node_modules" not in f) + [f"{HERE}/calls.py"]
    return {**bench.basis(runner, bench.server_id()), "set": "calls", "setCode": sha(*(open(f, "rb").read() for f in files))}


def choice(text):
    names, want = list(SET["configs"]), [x.strip() for x in text.split(",") if x.strip()]
    if want == ["all"]: return names
    if not want or any(w not in names and w not in {n.split("/")[0] for n in names} for w in want): sys.exit("refused: unknown configuration")
    return [n for n in names if n in want or n.split("/")[0] in want or n == SET["reference"]]


def plan(a):
    """The jobs of a full run: every size that counts, the same number of rounds of each. 10 calls are only for trials."""
    sizes = SET["full"] if a.calls == "all" else [a.calls]
    if set(sizes) - set(SET["sizes"]) or not 1 <= a.rounds <= 16: sys.exit("refused: unknown size or number of rounds")
    text = "jobs=" + json.dumps([{"calls": int(c), "round": a.first + k} for c in sorted(sizes, key=int, reverse=True) for k in range(a.rounds)], separators=(",", ":")); print(text)
    if os.environ.get("GITHUB_OUTPUT"): open(os.environ["GITHUB_OUTPUT"], "a").write(text + "\n")


def overloaded(run): return run["status"] == "ok" and (run["audio"]["delayP99Ms"] or 0) > SET["overloadedAboveMs"]


def marks(run):
    """What disturbed a run, by the limits of the message results."""
    lim = bench.CFG["noise"]; return [f"{text} {run[k]:.2f} cores" for k, text in (("stealCores", "taken by the host"), ("otherCores", "other load")) if (run.get(k) or 0) > lim[k]] + ["test server busy"] * bool(run.get("serverLimited"))


def build(a):
    args = {"BASE": bench.IMAGE, **{k: bench.PINS["images"][k] for k in ("GO_IMAGE", "RUST_IMAGE", "NODE_IMAGE")}}
    sys.exit(docker("build", "--progress", "plain", *(x for k, v in args.items() for x in ("--build-arg", f"{k}={v}")), "-f", f"{HERE}/calls/Dockerfile", "-t", SET["image"], ROOT).returncode)


def one(key, calls, seconds, network):
    clear = lambda: docker("rm", "-f", *NAMES, capture_output=True); clear(); c = SET["configs"][key]
    hard = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--ulimit", "nofile=65536:65536", "--pids-limit", "4096"]
    try:
        r = docker("run", "-d", "--name", NAMES[0], "--network", network, "--dns", "192.0.2.1", "--log-driver", "none", *hard, "--cpuset-cpus", SET["cpus"]["harness"], bench.server_id() or bench.SERVER, capture_output=True)
        if r.returncode: return {"status": "server-error", "why": "no container"}  # its message could name the image, so it is not printed
        spec = {"lib": c["lib"], "calls": calls, "seconds": seconds, **({"runtime": c["runtime"]} if "runtime" in c else {})}
        cmd = ["run", "--name", NAMES[1], "--network", f"container:{NAMES[0]}", "--log-driver", "none", "--tmpfs", "/work:size=1g,mode=1777", "--tmpfs", "/tmp:size=512m,mode=1777", *hard, SET["image"], json.dumps(spec), "--harness-cpus", SET["cpus"]["harness"], "--client-cpus", SET["cpus"]["client"]]
        try: p = docker(*cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120 + seconds + 30 * calls)
        except subprocess.TimeoutExpired: return {"status": "run-killed"}
        try: return json.loads(p.stdout.strip().split("\n")[-1])
        except ValueError: return {"status": "client-died", "why": f"exit {p.returncode}"}
    finally: clear()


def clean(r):
    """Only known numbers and known words leave the runner."""
    ok = ("ok", "timeout", "client-died", "outside-host", "out-of-memory", "server-error", "server-stalled", "run-killed", "harness-error"); a = r.get("audio") if isinstance(r.get("audio"), dict) else {}
    text = " ".join([str(r.get("why") or "")] + [str(x.get("text")) for x in r.get("errors") or []])
    return {"status": r.get("status") if r.get("status") in ok else "client-died", "correct": r.get("correct") is True, "serverLimited": r.get("serverLimited") is True, "lines": [k for k in SET["logLines"] if k in text] + ([k for k in bench.LOG_LINES if len(k) > 12 and k in text][:6] + re.findall(r"\bexit=-?\d{1,3}\b", text)[:1] if r.get("status") != "ok" else []), **{k: number(r.get(k)) for k in NUMBERS},
            "audio": {k: number(a.get(k)) for k in AUDIO}, "directions": [{k: x.get(k) if isinstance(x.get(k), bool) else number(x.get(k)) for k in SIDE} for x in a.get("directions") or []]}


def round_(a):
    pin(); names = choice(a.configs); os.makedirs(a.out, exist_ok=True); path = f"{a.out}/calls-{a.calls}-{a.round}-{a.network}.json"
    network = "none"
    if a.network == "internal":  # an address of its own, but still no way out: for stacks that ignore the loopback interface
        docker("network", "rm", NETWORK, capture_output=True); network = NETWORK
        if docker("network", "create", "--internal", NETWORK, capture_output=True).returncode: sys.exit("no network")
    order = bench.order(names, a.round) if len(names) > 3 else names + [SET["reference"]]; plan = [(k, s) for s in a.seconds for k in order]
    res = {"schema": 1, "set": "calls", "calls": a.calls, "round": a.round, "network": a.network, "basis": basis(a.runner), "commit": os.environ.get("GITHUB_SHA", ""), "machine": bench.machine(), "runs": []}
    for at, (key, seconds) in enumerate(plan):
        c = clean(one(key, a.calls, seconds, network)); res["runs"].append({"config": key, "seconds": seconds, "at": at, **c}); json.dump(res, open(path, "w"), indent=1); d = c["audio"]
        heard = " ".join(f"{x['verified']}/{x['offered']}" for x in c["directions"])
        print(f"{at + 1:>2}/{len(plan)} {key:<20} {seconds:>2} s: {c['status'] if c['status'] != 'ok' else 'ok' if c['correct'] else 'WRONG'} {heard} first audio {d['firstAudioMs']} ms, delay {d['delayP50Ms']} ms, CPU {c['cpuMsPerCallSecond']} ms per second and call, peak {c['peakMB']} MB, {c['wallS']} s {', '.join(c['lines'])}", flush=True)
    if a.network == "internal": docker("network", "rm", NETWORK, capture_output=True)


def report(a):
    rounds = sorted((json.load(open(f)) for f in glob.glob(f"{a.dir}/**/*.json", recursive=True)), key=lambda r: (r["calls"], r["network"], r["round"])); text = [f"# {SET['title']}", "", "Trial or full run of a comparison that is not on the results page. Both ends of every call are in one process.", ""]
    if not rounds: sys.exit("no rounds")
    show = lambda v, d: (lambda x: "" if not x else f"{statistics.median(x):,.{d}f}" + (f" ({min(x):,.{d}f} to {max(x):,.{d}f})" if len(x) > 1 else ""))([y for y in v if y is not None])
    for calls, network, seconds in sorted({(r["calls"], r["network"], x["seconds"]) for r in rounds for x in r["runs"]}):
        runs = [x for r in rounds if (r["calls"], r["network"]) == (calls, network) for x in r["runs"] if x["seconds"] == seconds]
        text += [f"## {calls} call{'s' * (calls > 1)}, {seconds} s, network: {'loopback only' if network == 'none' else 'internal'}", "", "| | Runs, correct | Audio found | CPU per second and call, ms | Idle memory, MB | Peak memory, MB | First audio after dialling, ms | Delay p50, ms | Delay p99, ms | Fed late | Not found or ended early |", "|---|" + "---:|" * 9 + "---|"]
        for k in SET["configs"]:
            x = [y for y in runs if y["config"] == k]; g = [y for y in x if y["status"] == "ok"]; f = lambda key, d: show([y[key] for y in g], d); u = lambda key, d: show([y["audio"][key] for y in g], d)
            if x: text.append(f"| {k} | {len(x)}, {sum(y['correct'] for y in x)} | {show([100 * (1 - y['audio']['missing'] / y['audio']['offered']) for y in g if y['audio']['offered']], 1)} % | {f('cpuMsPerCallSecond', 1)} | {f('idleMB', 0)} | {f('peakMB', 0)} | {u('firstAudioMs', 0)} | {u('delayP50Ms', 0)} | {u('delayP99Ms', 0)} | {u('lateFeed', 0)} | {', '.join(sorted({y['status'] for y in x if y['status'] != 'ok'} | {l for y in x for l in y['lines']}))} |")
        ratio = {k: {m: [] for m in RATIOS} for k in SET["configs"]}
        for r in rounds:
            if (r["calls"], r["network"]) != (calls, network): continue
            mine = [x for x in r["runs"] if x["seconds"] == seconds and x["status"] == "ok"]; get = lambda x, m: x["audio"][m] if m in AUDIO else x[m]
            for m in RATIOS:
                ref = [v for x in mine if x["config"] == SET["reference"] and (v := get(x, m))]
                for x in mine:
                    if ref and x["config"] != SET["reference"] and (v := get(x, m)): ratio[x["config"]][m].append(v / statistics.geometric_mean(ref))
        if any(v for q in ratio.values() for v in q.values()):
            text += ["", f"Against `{SET['reference']}` in the same round:", "", "| | " + " | ".join(RATIOS.values()) + " |", "|---|" + "---:|" * len(RATIOS)] + [f"| {k} | " + " | ".join(show(v, 2) and show(v, 2) + "×" for v in q.values()) + " |" for k, q in ratio.items() if any(q.values())]
        text += ["", f"Overloaded means that 1% of the audio came more than {SET['overloadedAboveMs']} ms late.", ""]
        for r in rounds:
            if (r["calls"], r["network"]) != (calls, network): continue
            bad = [f"{x['config']}: " + ", ".join(n) for x in r["runs"] if x["seconds"] == seconds and (n := marks(x) + ["overloaded"] * overloaded(x) + ["not correct"] * (not x["correct"]))]; text.append(f"- round {r['round']}, {r.get('machine', {}).get('cpu')}: {'; '.join(bad) or 'nothing to report'}")
        text += [""]
    text = "\n".join(text); print(text)
    if a.out: open(a.out, "w").write(text)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); q = p.add_subparsers(required=True)
    x = q.add_parser("build"); x.set_defaults(f=build)
    x = q.add_parser("plan"); x.set_defaults(f=plan); x.add_argument("--calls", default="all"); x.add_argument("--rounds", type=int, default=SET["rounds"]); x.add_argument("--first", type=int, default=0)
    x = q.add_parser("server"); x.set_defaults(f=lambda a: (pin(), bench.server(a)))
    x = q.add_parser("round"); x.set_defaults(f=round_); x.add_argument("--calls", type=int, choices=sorted(map(int, SET["sizes"])), default=1); x.add_argument("--seconds", type=lambda t: [int(v) for v in t.split(",") if v in ("6", "30")], default=[6, 30]); x.add_argument("--configs", default="all"); x.add_argument("--round", type=int, default=0); x.add_argument("--network", choices=("none", "internal"), default="none"); x.add_argument("--runner", default="ubuntu-24.04-arm"); x.add_argument("--out", default="out")
    x = q.add_parser("report"); x.set_defaults(f=report); x.add_argument("dir"); x.add_argument("--out")
    a = p.parse_args(); a.f(a)
