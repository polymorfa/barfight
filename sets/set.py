#!/usr/bin/env python3
"""Comparisons of their own beside the message results: the same workload, harness and test server, but other images, cores and tables.
Nothing here changes bench.py, harness/ or clients/, and nothing here is on the results page.

usage: set.py plan|build|round|report ..."""
import argparse, glob, json, os, re, statistics, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import bench, schedule
from bench import docker, number, sha

SETS = sorted(os.path.basename(os.path.dirname(f)) for f in glob.glob(f"{HERE}/*/set.json"))
NAMES = ("bench-server", "bench-client", "bench-postgres"); VOLUMES = ("bench-store", "bench-postgres")
KEYS = ("writes", "statements", "roundTrips", "opened", "logBytes", "cpuMs", "written", "clientWritten")


def words(x):
    """bench.words, but a message without a copy for its receiver is not put down to the test server: a sender without keys for a device leaves it out."""
    if x["code"] == "lostInServer": return f"{x['config']}: {x['value']} times a message was accepted and its receiver got no copy, also counted when the sender had no keys for that device and left it out"
    return bench.words(x)


def load(name):
    if name not in SETS: sys.exit("refused: unknown set")
    s = json.load(open(f"{HERE}/{name}/set.json")); s["name"] = s["files"] = name
    if "files_of" in s: s = {**json.load(open(f"{HERE}/{s['files_of']}/set.json")), **s, "files": s["files_of"]}  # the same image and settings with other configurations
    bench.CFG["reference"] = s["reference"]; return s


def basis(s, runner, image=None):
    """The basis of the message results, and all that only this set has."""
    files = sorted(f for f in {g for d in (s["name"], s["files"]) for g in glob.glob(f"{HERE}/{d}/**/*", recursive=True)} if os.path.isfile(f)) + [f"{HERE}/run.py", f"{HERE}/set.py"]
    return {**bench.basis(runner, image), "set": s["name"], "setCode": sha(*(open(f, "rb").read() for f in files))}


def choice(s, text):
    """`all`, or libraries or configurations with commas. The reference always runs."""
    want = [x.strip() for x in text.split(",") if x.strip()]; names = list(s["configs"])
    if want == ["all"]: return names
    bad = [w for w in want if w not in names and w not in {n.split("/")[0] for n in names}]
    if bad or not want: sys.exit("refused: unknown configuration")
    return [n for n in names if n in want or n.split("/")[0] in want or n == s["reference"]]


def plan(a):
    s = load(a.set); names = choice(s, a.configs); cells = list(s["cells"]) if a.cell == "all" else [a.cell]
    if set(cells) - set(s["cells"]) or not 0 <= a.rounds <= 16 or not a.rounds and any("rounds" not in s["cells"][c] for c in cells): sys.exit("refused: unknown size or number of rounds")
    jobs = [{"cell": c, "round": a.first * 16 + k, "minutes": min(350, (len(names) + 1) * s["cells"][c]["runTimeoutMinutes"] + 20)} for c in sorted(cells, key=int, reverse=True) for k in range(a.rounds or s["cells"][c]["rounds"])]
    text = f"configs={','.join(names)}\njobs={json.dumps(jobs, separators=(',', ':'))}\n"; print(text, end="")
    if os.environ.get("GITHUB_OUTPUT"): open(os.environ["GITHUB_OUTPUT"], "a").write(text)


def build(a):
    s = load(a.set); args = {"BASE": bench.IMAGE, **{k: bench.PINS["images"][k] for k in ("GO_IMAGE", "RUST_IMAGE", "NODE_IMAGE")}}
    text = open(f"{HERE}/{s['files']}/Dockerfile").read()
    sys.exit(docker("build", "--progress", "plain", *(x for k, v in args.items() if f"ARG {k}\n" in text for x in ("--build-arg", f"{k}={v}")), "-f", f"{HERE}/{s['files']}/Dockerfile", "-t", s["image"], ROOT).returncode)


# ---- run --------------------------------------------------------------------
def group(container): return next((g for g in (f"/sys/fs/cgroup/system.slice/docker-{container}.scope", f"/sys/fs/cgroup/docker/{container}") if os.path.isdir(g)), None)


def postgres(s, hard):
    """Postgres of a pinned version with its default settings, on the disk of the runner and a core of its own. Returns the folder of its counters."""
    P = s["postgres"]; tune = [x for k, v in P["settings"].items() for x in ("-c", f"{k}={v}")]
    r = docker("run", "-d", "--name", NAMES[2], "--network", f"container:{NAMES[0]}", "--log-driver", "none", "--user", "postgres", "--cpuset-cpus", s["cpus"]["database"], *hard, "--tmpfs", "/tmp", "--tmpfs", "/var/run/postgresql:mode=1777",
               "-v", f"{VOLUMES[1]}:/var/lib/postgresql", "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", f"POSTGRES_INITDB_ARGS={P['initdb']}", P["image"], *tune, capture_output=True)
    return group(r.stdout.strip()) if not r.returncode else None


def delay(ms):
    """Half of the time each way, only for the port of Postgres. The time the harness then measures for one question is in the results."""
    pid = docker("inspect", "-f", "{{.State.Pid}}", NAMES[0], capture_output=True).stdout.strip(); tc = lambda *c: subprocess.run(["sudo", "nsenter", "-t", pid, "-n", "tc", *c], capture_output=True).returncode == 0
    return pid.isdigit() and all((tc("qdisc", "add", "dev", "lo", "root", "handle", "1:", "prio", "bands", "4", "priomap", *"1111111111111111"), tc("qdisc", "add", "dev", "lo", "parent", "1:4", "handle", "40:", "netem", "delay", f"{int(ms * 500)}us", "limit", "100000"),
                                  *(tc("filter", "add", "dev", "lo", "parent", "1:", "protocol", "ip", "prio", "1", "u32", "match", "ip", way, "5432", "0xffff", "flowid", "1:4") for way in ("sport", "dport"))))


def one(s, key, cell):
    """As bench.one(), with a folder on the disk for the store and, if the configuration needs it, Postgres beside the client."""
    c = s["configs"][key]; clear = lambda: (docker("rm", "-f", *NAMES, capture_output=True), docker("volume", "rm", "-f", *VOLUMES, capture_output=True)); clear()
    hard = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--ulimit", "nofile=65536:65536", "--pids-limit", "4096"]
    spec = {**{k: v for k, v in c.items() if k not in ("durability", "setup")}, "n": s["cells"][cell]["n"], "records": False}
    try:
        r = docker("run", "-d", "--name", NAMES[0], "--network", "none", "--dns", "192.0.2.1", "--log-driver", "none", *hard, "--cpuset-cpus", s["cpus"]["harness"], bench.server_id() or bench.SERVER, capture_output=True)
        if r.returncode: return {"status": "server-error", "why": "no container"}  # its message could name the image, so it is not printed
        mount = []
        if c.get("store") == "postgres":
            folder = postgres(s, hard)
            if not folder: return {"status": "server-error", "why": "no Postgres"}
            mount = ["-v", f"{folder}:/store-cgroup:ro"]
            if c.get("delayMs") and not delay(c["delayMs"]): return {"status": "server-error", "why": "no delay"}
        cmd = ["run", "--name", NAMES[1], "--network", f"container:{NAMES[0]}", "--log-driver", "none", "--tmpfs", "/work:size=3g,mode=1777", "--tmpfs", f"/tmp:size={bench.CFG['tmpMB']}m,mode=1777", "-v", f"{VOLUMES[0]}:/work/store", *mount, *hard,
               s["image"], json.dumps(spec), "--harness-cpus", s["cpus"]["harness"], "--client-cpus", s["cpus"]["client"]]
        try: p = docker(*cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=s["cells"][cell]["runTimeoutMinutes"] * 60)
        except subprocess.TimeoutExpired: return {"status": "run-killed"}
        try: return {**json.loads(p.stdout.strip().split("\n")[-1]), "serverPeakMB": bench.memory_peak(r.stdout.strip())}
        except ValueError:
            oom = docker("inspect", "-f", "{{.State.OOMKilled}}", NAMES[1], capture_output=True).stdout.strip() == "true"
            return {"status": "out-of-memory" if oom else "client-died", "why": f"exit {p.returncode}"}
    finally: clear()


def why(s, r):
    """The reason of a run that ended early: a fixed text, what a client said before it connected anywhere, or known texts. Never anything else."""
    text = str(r.get("why") or ""); known = [k for k in s["logLines"] if k in text]
    if m := re.search(r"load: [^\n\]]{1,300}", text): return m.group(0)
    if text in ("no container", "no Postgres", "Postgres gave no answer", "no delay") or re.fullmatch(r"exit -?\d+", text): return text
    if known: return ", ".join(known)
    return bench.stopped(r) if str(r.get("status")).startswith("server-") else "not known"


def clean(s, r):
    """bench.clean() for the measurement, and only known numbers of the database."""
    c = bench.clean(r); c.pop("samples"); d = r.get("store") if isinstance(r.get("store"), dict) else {}
    some = lambda x: {k: number(x.get(k)) for k in KEYS if isinstance(x, dict) and x.get(k) is not None}
    c["store"] = {"kind": d.get("kind") if d.get("kind") in ("sqlite", "postgres") else None, **{k: number(d.get(k)) for k in ("fsyncMs", "roundTripMs", "idleMB", "peakMB", "sizeMB", "connections")}, "connect": some(d.get("connect")), "phases": {p: some((d.get("phases") or {}).get(p)) for p in bench.WORK and [x["name"] for x in bench.WORK["phases"]]}}
    c["storeLines"] = {}
    for x in r.get("errors") or []:
        for k in s["logLines"]:
            if k in str(x.get("text")): c["storeLines"][k] = c["storeLines"].get(k, 0) + int(number(x.get("n")) or 0); break
    if c["status"] != "ok": c["why"] = why(s, r)
    if c["store"]["kind"] == "postgres":  # the database is a part of what is measured, not another program
        for p, load in c["load"].items():
            wall = {x[0]: x[2] for x in schedule.spec(bench.WORK, (r.get("cell") or {}).get("n", 250))}[p] * 1000; used = c["store"]["phases"].get(p, {}).get("cpuMs")
            if used and load["otherCores"]: load["otherCores"] = max(0, round(load["otherCores"] - used / wall, 4))
    return c


def round_(a):
    s = load(a.set); names = choice(s, a.configs)
    if a.cell not in s["cells"]: sys.exit("refused: unknown size")
    os.makedirs(a.out, exist_ok=True); path = f"{a.out}/{a.set}-{a.cell}-{a.round}.json"; order = bench.order(names, a.round) if len(names) > 3 else names + [s["reference"]]
    res = {"schema": 1, "set": a.set, "cell": a.cell, "round": a.round, "configs": names, "basis": basis(s, a.runner, bench.server_id()), "commit": os.environ.get("GITHUB_SHA", ""), "machine": bench.machine(), "runs": [], **({"candidate": os.environ["COMMIT"]} if "candidate" in s else {})}
    if any(s["configs"][n].get("store") == "postgres" for n in names) and docker("pull", "-q", s["postgres"]["image"], capture_output=True).returncode: sys.exit("could not fetch Postgres")
    for at, key in enumerate(order):
        r = one(s, key, a.cell)
        if r.get("status") == "server-error" and bench.stopped(r) == bench.REPEAT and not r.get("phases"): r = {**one(s, key, a.cell), "again": True}
        c = clean(s, r); c |= {"repeated": bench.REPEAT} if r.get("again") else {}; res["runs"].append({"config": key, "at": at, **c}); json.dump(res, open(path, "w"), indent=1)
        m, d = c["metrics"], c["store"]; bad = {k: v for k in bench.FAULTS if (v := bench.total(c, k))}; over = bench.overloaded(c)
        print(f"{at + 1:>2}/{len(order)} {key:<28} {c['status'] if c['status'] != 'ok' else 'ok' if c['correct'] else 'WRONG'} {c.get('why', '')} {bad or ''} {'OVERLOADED ' + ','.join(over) if over else ''} dm {m['dmP50']} ms, group {m['groupP50']} ms, cpu {m['cpuMixed']} ms, peak {m['peakMB']} MB, connect {m['connectS']} s, {c['wallS']} s {c['storeLines'] or ''}", flush=True)
    if len(names) == len(s["configs"]): res["noise"] = bench.noise(res); print("noise:", "; ".join(map(words, res["noise"])) or "none")
    json.dump(res, open(path, "w"), indent=1)


# ---- report -----------------------------------------------------------------
def per(run, phase, key):
    """A counter of the database per delivered message of a phase."""
    v, n = run["store"]["phases"].get(phase, {}).get(key), run["load"].get(phase, {}).get("deliveries"); return v / n if v is not None and n else None


def show(values, digits):
    v = [x for x in values if x is not None]
    if not v: return ""
    f = lambda x: f"{x:,.{digits}f}"; return f(v[0]) if len(v) == 1 else f"{f(statistics.median(v))} ({f(min(v))} to {f(max(v))})"


def report(a):
    rounds = sorted((json.load(open(f)) for f in glob.glob(f"{a.dir}/**/*.json", recursive=True)), key=lambda r: (int(r["cell"]), r["round"])); text = []
    if not rounds: sys.exit("no rounds")
    s = load(rounds[0]["set"]); text += [f"# {s['title']}", "", "Trial or full run of a comparison that is not on the results page. Per message means per delivered message.", ""]
    if "candidate" in s: text += [f"`{s['candidate']}` is not released. It was built from the source code of commit {', '.join(sorted({r['candidate'] for r in rounds}))}.", ""]
    for cell in dict.fromkeys(r["cell"] for r in rounds):
        rs = [r for r in rounds if r["cell"] == cell]; good = lambda k: [x for r in rs for x in r["runs"] if x["config"] == k and x["status"] == "ok"]; m = lambda k, name, d: show([x["metrics"][name] for x in good(k)], d)
        text += [f"## {cell} connections, {len(rs)} round{'s' * (len(rs) > 1)}", "", "| | Runs, correct | Direct p50, ms | Direct p99, ms | Group of 32 p50, ms | First to 256 p50, ms | Client CPU per message, mixed, ms | Client CPU per message, direct, ms | Idle memory, MB | Peak memory, MB | Connect all, s |", "|---|" + "---:|" * 10]
        for k in s["configs"]:
            x = [y for r in rs for y in r["runs"] if y["config"] == k]
            if x: text.append(f"| {k} | {len(x)}, {sum(y['correct'] for y in x)} | {m(k, 'dmP50', 2)} | {m(k, 'dmP99', 1)} | {m(k, 'groupP50', 2)} | {m(k, 'firstP50', 0)} | {m(k, 'cpuMixed', 2)} | {m(k, 'cpuDm', 2)} | {m(k, 'idleMB', 0)} | {m(k, 'peakMB', 0)} | {m(k, 'connectS', 1)} |")
        text += [f"| {k} | {v} |" + " |" * 9 for k, v in s["empty"].items()] + [""]
        tables = [(f"Against the same library with `{s['pairs']}`, in the same round:", lambda k: f"{k.split('/')[0]}/{s['pairs']}")]
        if "versus" in s: tables.insert(0, (f"`{s['versus'][0]}` against `{s['versus'][1]}` with the same setup, in the same round. Below 1 is less time, CPU or memory:", lambda k: k.replace(s["versus"][0] + "/", s["versus"][1] + "/")))
        for title, other in tables:
            text += [title, "", "| | " + " | ".join(bench.METRICS[k][0] for k in ("dmP50", "dmP99", "groupP50", "firstP50", "cpuMixed", "cpuDm", "peakMB", "connectS")) + " |", "|---|" + "---:|" * 8]
            for k in s["configs"]:
                base = other(k); cols = []
                if k == base: continue
                for name in ("dmP50", "dmP99", "groupP50", "firstP50", "cpuMixed", "cpuDm", "peakMB", "connectS"):
                    q = []
                    for r in rs:
                        v, b = ([x["metrics"][name] for x in r["runs"] if x["config"] == n and x["status"] == "ok" and x["metrics"][name] is not None] for n in (k, base))
                        if v and b: q.append(statistics.mean(v) / statistics.mean(b))
                    cols.append(show(q, 2) and show(q, 2) + "×")
                if any(cols): text.append(f"| {k} | " + " | ".join(cols) + " |")
            text += [""]
        if "postgres" in s:
            text += ["", "| | Setup | Durability | Changes saved per message, mixed / direct | SQL statements per message, mixed / direct | Messages to Postgres and back per message, mixed | Postgres CPU per message, mixed, ms | Postgres idle / peak memory, MB | Written to disk per message, mixed, kB | One question to Postgres, ms | A safe write of 4 kB on this disk, ms | Connections to Postgres | Size of the database, MB | Changes saved per message, group of 32 | SQL statements per message, group of 32 | New connections to Postgres per message, direct / group of 32 |", "|---|---|---|" + "---:|" * 13]
            for k, c in s["configs"].items():
                if not c.get("store") or not good(k): continue
                g = good(k); of = lambda g, key, d, p='group-32': show([per(x, p, key) for x in g], d); two = lambda key, d: " / ".join(show([per(x, p, key) for x in g], d) for p in ("mixed", "dm")); f = lambda key, d: show([x["store"][key] for x in g], d)
                disk = show([v / 1000 for x in g if (v := (per(x, "mixed", "written") or 0) + (per(x, "mixed", "clientWritten") or 0))], 1)
                pg = c["store"] == "postgres"
                text.append(f"| {k} | {c['setup']} | {c['durability']} | {two('writes', 2)} | {two('statements', 1) if pg else 'not counted'} | {show([per(x, 'mixed', 'roundTrips') for x in g], 1) if pg else ''} | {show([per(x, 'mixed', 'cpuMs') for x in g], 2) if pg else ''} | {f('idleMB', 0) + ' / ' + f('peakMB', 0) if pg else ''} | {disk} | {f('roundTripMs', 2)} | {f('fsyncMs', 2)} | {f('connections', 0) if pg else ''} | {f('sizeMB', 1)} | {of(g, 'writes', 2)} | {of(g, 'statements', 1) if pg else 'not counted'} | {of(g, 'opened', 2, 'dm') + ' / ' + of(g, 'opened', 2) if pg else ''} |")
        text += ["", "Faults, runs that ended early and known lines of the logs:", ""]
        for r in rs:
            for x in r["runs"]:
                bad = {k: v for k in bench.FAULTS if (v := bench.total(x, k))}; bits = [x["status"] + ": " + x["why"] if x["status"] != "ok" else "", ", ".join(f"{k} {v}" for k, v in bad.items()), "overloaded: " + ", ".join(bench.overloaded(x)) if bench.overloaded(x) else "", "log: " + ", ".join(f"{k} {v}" for k, v in (x["storeLines"] | x["logLines"]).items()) if x["storeLines"] or x["logLines"] else "", "server busy: " + ", ".join(x["serverLimited"]) if x["serverLimited"] else ""]
                if any(bits): text.append(f"- round {r['round']}, {x['config']}: " + "; ".join(filter(None, bits)))
            text.append(f"- round {r['round']}: {r['machine']['cpu']}, {sum(x['wallS'] or 0 for x in r['runs']) / 60:.0f} minutes of runs; noise: {'; '.join(map(words, r.get('noise') or [])) or 'none'}")
        text.append("")
    text = "\n".join(text); print(text)
    if a.out: open(a.out, "w").write(text)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); q = p.add_subparsers(required=True)
    x = q.add_parser("plan"); x.set_defaults(f=plan); x.add_argument("set"); x.add_argument("--cell", default="all"); x.add_argument("--configs", default="all"); x.add_argument("--rounds", type=int, default=1); x.add_argument("--first", type=int, default=0)
    x = q.add_parser("build"); x.set_defaults(f=build); x.add_argument("set")
    x = q.add_parser("round"); x.set_defaults(f=round_); x.add_argument("set"); x.add_argument("--cell", default="50"); x.add_argument("--configs", default="all"); x.add_argument("--round", type=int, default=0); x.add_argument("--runner", default="ubuntu-24.04-arm"); x.add_argument("--out", default="out")
    x = q.add_parser("report"); x.set_defaults(f=report); x.add_argument("dir"); x.add_argument("--out")
    a = p.parse_args(); a.f(a)
