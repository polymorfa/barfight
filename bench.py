#!/usr/bin/env python3
"""Plans, runs and reports the benchmark. Needs Python 3.10+ and Docker, nothing else.

  bench.py check                                   pins, settings and workflow agree with each other
  bench.py plan --runner L --cell C --rounds N     prints the job matrix (GitHub outputs); the cell "all" means every size, "small" a first check with 20 and 50 connections
  bench.py pin LIBRARY VERSION                     changes a version and its lock file
  bench.py processor, place, more                  run inside the workflow: is this the right processor, is this job still needed, which sizes need more rounds
  bench.py server                                  fetches the private test server; reads its key from TEST_SERVER_KEY (only on GitHub)
  bench.py build                                   builds the image with all clients
  bench.py round --cell conns-250 --round 0 --out DIR   one complete round: every library once, the reference twice
  bench.py report DIR                              ratios inside each round, then median and spread over the rounds

`round` needs the local image `test-server`. Clients share its network, which has no interface but loopback.
"""
import argparse, base64, concurrent.futures, glob, gzip, hashlib, inspect, json, math, os, re, shutil, statistics, subprocess, sys, tempfile, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(f"{HERE}/bench.json"))
PINS = json.load(open(f"{HERE}/versions.json"))
WORK = json.load(open(f"{HERE}/harness/workload.json"))
SERVER, IMAGE = "test-server", f"{CFG['name']}-clients"
STATUS = ("ok", "timeout", "client-died", "outside-host", "out-of-memory", "server-error", "server-stalled", "run-killed")
sys.path.insert(0, f"{HERE}/harness")
import analyze

PHASES = ("prime", "mixed", "dm", "group-32", "first-256")
COUNTS, REASONS = tuple(analyze.COUNTS), tuple(analyze.REASON_NAMES)
STAGES = ("send", "way to the server", "server", "receiver")
METRICS = {  # key: (title, unit, digits)
    "dmP50": ("Direct p50", "ms", 2), "dmP99": ("Direct p99", "ms", 1), "groupP50": ("Group of 32 p50", "ms", 2),
    "firstP50": ("First to new group of 256, p50", "ms", 0), "cpuMixed": ("CPU per message, mixed", "ms", 2), "cpuDm": ("CPU per message, direct", "ms", 2),
    "cpuGroup": ("CPU per message, group", "ms", 3), "cpuFirst": ("CPU per message, first to new groups", "ms", 2), "peakMB": ("Peak memory", "MB", 0), "idleMB": ("Idle memory", "MB", 0), "connectS": ("Connect all", "s", 1)}
FAULTS = ("lost", "failed", "notFinished", "duplicated", "undecryptable", "outOfOrder", "wrongPayload", "wrongHash", "downloadFailed", "mediaMissing", "mediaUnfinished", "unexpectedReceiver")
OWN_LINES = ("download failed", "send failed", "member change failed", "read receipt failed", "typing failed")  # what the clients of this repository write
CASES = ("the connection was replaced within 20 s", "the connection stayed", "no keys on the server when the library says connected", "keys on the server when the library says connected", "no keys on the server when we count it as connected", "keys on the server when we count it as connected", "no answer about the keys", "never sent", "before the confirmation", "within 60 s of the confirmation", "over 60 s after the confirmation", "phone", "unknown device", "keys were uploaded", "keys were not uploaded yet", "device was left out before", "device was never left out")  # groups of clients/node/libs.mjs, only with --diagnose
LOG_LINES = (*OWN_LINES, *(f"case: {c}" for c in CASES), "Invalid LID-PN mapping", *open(f"{HERE}/log-lines.txt").read().split("\n")[:-1], "reconnect", "presence")  # texts from the public source of the libraries, longest first; all others are only counted
PHASE_OF = {"dmP50": "dm", "dmP99": "dm", "groupP50": "group-32", "firstP50": "first-256", "cpuMixed": "mixed", "cpuDm": "dm", "cpuGroup": "group-32", "cpuFirst": "first-256"}


def docker(*a, **k): return subprocess.run(["docker", *a], text=True, **k)


# ---- plan -------------------------------------------------------------------
def chosen(c):
    """The name that chooses a configuration: its library, or a name of its own for one that is only measured to compare builds. Such a one is not part of "all" and never on the page."""
    return CFG["configs"][c].get("extra") or CFG["configs"][c]["lib"]


def configs(cell, libs=None, part=""):
    """The configurations of a round. With a choice of libraries only theirs, and always the reference."""
    want = CFG["cells"][cell]["configs"]
    return [c for c in (CFG["configs"] if want == "all" else want) if "notReady" not in CFG["configs"][c] and (not part or c == CFG["reference"] or CFG["configs"][c]["runtime"] == part) and (c == CFG["reference"] or (chosen(c) in libs if libs else "extra" not in CFG["configs"][c]))]


def choice(text):
    """`all`, `usual` for the libraries of a normal run (bench.json), or names from versions.json with commas, each with an optional @version that must be the pinned one. Returns None for all."""
    can = list(dict.fromkeys(chosen(k) for k, c in CFG["configs"].items() if "notReady" not in c)); full = {c["lib"] for c in CFG["configs"].values() if "notReady" not in c and "extra" not in c}; want = []
    for x in filter(None, (p.strip() for p in text.split(","))):
        name, _, version = x.partition("@")
        if name == "all" and not version: want += full; continue
        if name == "usual" and not version: want += CFG["usual"]; continue
        if name not in can: sys.exit(f"refused: unknown library, or not switched on. Known: {', '.join(can)}")
        pin = PINS["libraries"][next(c["lib"] for k, c in CFG["configs"].items() if chosen(k) == name)]
        if version and version not in (pin["version"], pin.get("commit")): sys.exit(f"refused: {name} is pinned to {pin['version']}. Run `python3 bench.py pin {name} VERSION`, commit the change, then start again")
        want.append(name)
    if not want: sys.exit("refused: no library chosen")
    return None if set(want) == full else [n for n in can if n in want]


def order(names, r, references=2):
    """Every round starts at another library and every second one runs backwards. The reference runs twice, half a round apart, or once where that takes too long."""
    first = names[r * 4 % len(names)]; names = names[::-1] if r % 2 else names
    k = names.index(first); names = names[k:] + names[:k]
    if references == 1: return names
    at = names.index(CFG["reference"]); half = len(names) // 2 + 1
    names.insert(at + half if at + half <= len(names) else at - half + 1, CFG["reference"])
    return names


def ready():
    """The sizes of a complete comparison."""
    return [c for c, x in CFG["cells"].items() if "notReady" not in x and not x.get("onlyCheck")]


GROUPS = {"page": lambda: [], "add": lambda: [], "all": ready, "small": lambda: ["conns-20", "conns-50"], "quick": lambda: [CFG["defaultCell"]]}
PARTS = {"quick": ("node", "bun")}  # the quick check measures each runtime on machines of its own, with the reference beside it


def jobs_for(need, libs, first, parts=("",)):
    """The jobs of one wave. `need`: {size: rounds}. Each size gets more jobs than rounds: a job ends within seconds when it is on another processor or when the size is full.
    One job of each size after another, the largest size first, so that all sizes start together."""
    cells = sorted(need, key=lambda c: -CFG["cells"][c]["n"]); out = []
    minutes = lambda c, p: min(350, math.ceil((len(configs(c, libs, p)) + 1) * CFG["cells"][c]["runTimeoutMinutes"] + 20))
    for k in range(max(need.values(), default=0) * CFG["rounds"]["candidates"]):
        out += [{"name": f"{c} {p}".strip(), "cell": c, "part": p, "round": first + k, "need": need[c], "minutes": minutes(c, p)} for c in cells for p in parts if k < need[c] * CFG["rounds"]["candidates"]]
    return out


def plan(a):
    if a.runner not in CFG["runners"]["allowed"]: sys.exit("refused: not a standard runner label")
    if a.runner not in CFG["server"]["runners"]: sys.exit("refused: the test server's image does not run on this kind of machine")
    libs = choice(a.libraries)
    if a.cell not in GROUPS and a.cell not in CFG["cells"]: sys.exit("refused: unknown cell")
    if a.cell not in GROUPS and "notReady" in CFG["cells"][a.cell]: sys.exit(f"cell {a.cell} is not ready: {CFG['cells'][a.cell]['notReady']}")
    if not 1 <= a.rounds <= CFG["rounds"]["max"]: sys.exit(f"refused: 1 to {CFG['rounds']['max']} rounds")
    if a.cell == "small": a.rounds = 1
    cells = GROUPS[a.cell]() if a.cell in GROUPS else [a.cell]
    out = {"runner": a.runner, "cell": a.cell, "libraries": ",".join(libs) if libs else "all", "parallel": CFG["rounds"]["maxParallel"], "jobs": json.dumps(jobs_for({c: a.rounds for c in cells}, libs, a.first * 100, PARTS.get(a.cell, ("",))), separators=(",", ":"))}
    answer(**out)


def answer(**out):
    """Prints the values and hands them to the next step of a job on GitHub."""
    text = "".join(f"{k}={v}\n" for k, v in out.items()); print(text, end="")
    if os.environ.get("GITHUB_OUTPUT"): open(os.environ["GITHUB_OUTPUT"], "a").write(text)


PLACE = "Take a place"  # the name of this step in the workflow


def processor(a):
    """The first step of a round: only one kind of processor is measured. A job on another one ends here, before anything is loaded."""
    cpu = machine()["cpu"]; right = cpu == CFG["processor"]; answer(right="yes" if right else "no")
    if not right: print(f"::notice::Skipped, other processor: {cpu}")


def place(a):
    """Whether this job still has to measure. The first jobs of a size on the right processor do, by the time they came here; the others end. Results play no part: there are none yet.
    When GitHub does not answer, the job measures. A round too many does no harm, and it counts like the others."""
    mine = f"{a.wave} {a.name} {a.round}"; rank = 0
    for _ in range(4):
        time.sleep(4)
        try:
            jobs = []
            for page in (1, 2):
                r = urllib.request.Request(f"https://api.github.com/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}/jobs?per_page=100&page={page}", headers={"authorization": f"Bearer {os.environ['GH_TOKEN']}", "accept": "application/vnd.github+json"})
                jobs += json.load(urllib.request.urlopen(r, timeout=10))["jobs"]
            came = in_order(jobs, f"{a.wave} {a.name} ")
        except (OSError, ValueError, KeyError) as e: print(f"no answer from GitHub: {type(e).__name__}"); continue
        if mine in came: rank = came.index(mine); break
    go = rank < a.need; answer(go="yes" if go else "no"); print(f"number {rank + 1} of {a.need}" + ("" if go else ": this size is complete, so the job ends")); 
    if not go: print("::notice::Not needed, the rounds of this size are complete")


def in_order(jobs, prefix):
    """The names of the jobs of one size that reached the step above, in the order they did."""
    came = [(s["started_at"], j["id"], j["name"]) for j in jobs if j["name"].startswith(prefix) for s in j.get("steps") or [] if s["name"] == PLACE and s.get("started_at") and s.get("conclusion") != "skipped"]
    return [name for *_, name in sorted(came)]


def swings(v):
    """Whether the reference was so near its limit in a part that its own values swing: the highest of its rounds is more than bench.json allows times the lowest. A ratio to it then says nothing."""
    return len(v) > 1 and max(v) > CFG["ownTimes"] * min(v)


def half_range(v):
    """How far the true ratio may lie from the mean of these ratios, as a share: half of the 95% range (Student's t on the logarithms)."""
    t = (12.71, 4.30, 3.18, 2.78, 2.57, 2.45, 2.36, 2.31, 2.26, 2.23, 2.20, 2.18, 2.16, 2.14, 2.13)
    return math.expm1(t[min(len(v) - 2, 14)] * statistics.stdev(map(math.log, v)) / math.sqrt(len(v))) if len(v) > 1 else math.inf


def more(a):
    """After the first wave: which sizes need more rounds. Missing ones are started again; a size gets as many again when a main number of a library is less exact than bench.json asks for.
    Only the spread between the rounds decides, never whether a result is good or bad. A value for which the reference was overloaded in a round, or for which its own rounds swing, is left out: more rounds would not help there."""
    rounds, libs, jobs, W = load(a.dir), choice(a.libraries), json.loads(a.jobs), CFG["secondWave"]; need = {j["name"]: j for j in jobs}; want = {}
    for name, j in need.items():
        rs = [r for r in rounds if r["cell"] == j["cell"] and r.get("part", "") == j["part"] and valid(r)]; missing = j["need"] - len(rs)
        if missing > 0: print(f"{name}: {missing} rounds are missing"); want[name] = missing; continue
        if j["part"] or j["need"] < CFG["rounds"]["default"]: continue  # the quick check and first checks stay short
        ratio = [ratios(r) for r in rs]; wide = {}; busy = {k for k in W["metrics"] if any(overloaded(x, k) for r in rs for x in ref_runs(r)) or swings([statistics.geometric_mean(v) for r in rs if (v := [x["metrics"][k] for x in ref_runs(r) if x["metrics"][k]])])}
        if busy: print(f"{name}: not looked at, because the reference was at its limit there: " + ", ".join(METRICS[k][0] for k in W["metrics"] if k in busy))
        for c in configs(j["cell"], libs):
            for k in (k for k in W["metrics"] if k not in busy):
                v = [q[c][k] for q in ratio if k in q.get(c, {})]
                if len(v) > 1 and (h := half_range(v)) > W["within"]: wide[f"{c}, {METRICS[k][0]}"] = h
        if wide: want[name] = CFG["rounds"]["default"]; print(f"{name}: a second wave, because these are less exact than {W['within']:.0%}: " + "; ".join(f"{k} (within {h:.0%})" for k, h in wide.items()))
        else: print(f"{name}: exact enough")
    first = max((j["round"] for j in jobs), default=0) + 1
    answer(jobs=json.dumps([x for n, k in want.items() for x in jobs_for({need[n]["cell"]: k}, libs, first, (need[n]["part"],))], separators=(",", ":")))

def pin(a):
    """Changes the version of one library in versions.json and in its lock file. Needs npm, go or cargo; nothing of the library is run."""
    text = open(f"{HERE}/versions.json").read(); x = PINS["libraries"].get(a.library) or sys.exit("unknown library"); here = lambda d, *c: subprocess.run(c, cwd=f"{HERE}/{d}", check=True)
    if x["source"] == "git":
        if not re.fullmatch(r"[0-9a-f]{40}", a.version): sys.exit("give the full commit")
        line = next(l for l in text.split("\n") if l.strip().startswith(f'"{a.library}":')); new = re.sub(r'"commit": (null|"[0-9a-f]*")', f'"commit": "{a.version}"', line)
    else:
        if not re.fullmatch(r"v?[0-9][0-9A-Za-z.+-]*", a.version): sys.exit("give an exact version")
        line = next(l for l in text.split("\n") if l.strip().startswith(f'"{a.library}":')); new = line.replace(f'"version": "{x["version"]}"', f'"version": "{a.version}"')
        if x["source"] == "npm":
            d = f"clients/node/libs/{a.library}"; open(f"{HERE}/{d}/package.json", "w").write(json.dumps({"private": True, "dependencies": {x["package"]: a.version, **x.get("with", {})}}) + "\n"); here(d, "npm", "install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund", "--legacy-peer-deps")
        elif x["source"] == "go":
            with tempfile.TemporaryDirectory() as d:  # as in the Dockerfile: each library has its own module
                files = {f"{a.library}.mod": "go.mod", f"{a.library}.sum": "go.sum"}; copy = shutil.copyfile
                for f, t in files.items(): copy(f"{HERE}/clients/go/{f}", f"{d}/{t}")
                for f in ("main.go", "memstore.go"): open(f"{d}/{f}", "w").write(open(f"{HERE}/clients/go/{f}").read().replace("LIBRARY", x["package"]))
                for c in (["get", f"{x['package']}@{a.version}"], ["mod", "tidy"]): subprocess.run(["go", *c], cwd=d, check=True)
                for f, t in files.items(): copy(f"{d}/{t}", f"{HERE}/clients/go/{f}")
        else:
            f = f"{HERE}/clients/rust/Cargo.toml"; s = open(f).read(); open(f, "w").write(s.replace(f'{x["package"]} = "={x["version"]}"', f'{x["package"]} = "={a.version}"')); here("clients/rust", "cargo", "update", "-p", x["package"], "--precise", a.version)
    open(f"{HERE}/versions.json", "w").write(text.replace(line, new)); print("pinned. Run `python3 bench.py check` and commit")


# ---- the private test server ----------------------------------------------------
def server(a):
    """Clones one pinned commit of a private repository with a read-only key, checks the file and loads it. Prints only fixed words.
    The key and the file are gone from the machine when this returns, before any library is on it."""
    S, key = CFG["server"], os.environ.pop("TEST_SERVER_KEY", ""); d = tempfile.mkdtemp(); shut = lambda path, flags: os.open(path, flags, 0o600)
    try:
        if not key: sys.exit("the test server's key is missing")
        with open(f"{d}/key", "w", opener=shut) as f: f.write(key.replace("\r", "").strip() + "\n")
        with open(f"{d}/hosts", "w") as f: f.write(S["hostKey"] + "\n")
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_SSH_COMMAND": f"ssh -F /dev/null -i {d}/key -o IdentitiesOnly=yes -o IdentityAgent=none -o StrictHostKeyChecking=yes -o UserKnownHostsFile={d}/hosts -o GlobalKnownHostsFile=/dev/null"}
        run = lambda *c, **k: subprocess.run(c, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **k)
        run("git", "init", "-q", f"{d}/r")
        if run("git", "-C", f"{d}/r", "fetch", "-q", "--depth", "1", f"git@github.com:{S['repository']}.git", S["commit"]).returncode or run("git", "-C", f"{d}/r", "checkout", "-q", "--detach", S["commit"]).returncode: sys.exit("could not fetch the test server")
        os.remove(f"{d}/key"); path = f"{d}/r/{S['file']}"
        with open(path, "rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != S["sha256"]: sys.exit("the test server's file has another checksum")
        z = subprocess.Popen(["zstd", "-dc", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL); loaded = run("docker", "load", "-q", stdin=z.stdout)
        if loaded.returncode or z.wait() or server_id() not in S["image"]: sys.exit("the test server could not be loaded, or it is another image")
    finally: shutil.rmtree(d, ignore_errors=True)
    print("test server ready")


def server_id(): return docker("image", "inspect", "-f", "{{.Id}}", SERVER, capture_output=True).stdout.strip()


def sha(*parts):
    h = hashlib.sha256()
    for p in parts: h.update(p if isinstance(p, bytes) else p.encode()); h.update(b"\0")
    return h.hexdigest()[:12]


def basis(runner, image=None):
    """What must be the same for results that stand in one table: the workload, the measuring code, the test server, the base images and the kind of runner.
    The adapter of a library is not part of it, but its hash is kept with each result."""
    files = sorted(f"harness/{f}" for f in os.listdir(f"{HERE}/harness") if f.endswith(".py")) + ["clients/node/client.mjs", "clients/node/guard.cjs"]
    code = [open(f"{HERE}/{f}", "rb").read() for f in files] + [inspect.getsource(f) for f in (one, clean, order, ratios)] + [json.dumps({k: CFG[k] for k in ("reference", "processor", "cpus", "tmpMB", "p99MinSends")}, sort_keys=True)]
    return {"workload": sha(open(f"{HERE}/harness/workload.json", "rb").read()), "harness": sha(*code), "server": CFG["server"]["sha256"][:12] if image is None or image in CFG["server"]["image"] else "other",
            "images": sha(json.dumps(PINS["images"], sort_keys=True)), "runner": runner}


# ---- run --------------------------------------------------------------------
def part_key(name, system=None):
    """What one library's part of the image depends on: its pin, its own files, the images and the steps that build it. Nothing of another library."""
    x = PINS["libraries"][name]; read = lambda f: open(f"{HERE}/{f}", "rb").read(); kind = x["source"]
    files = {"npm": [f"clients/node/libs/{name}/{f}" for f in ("package.json", "package-lock.json")], "git": ["clients/node/from-source.sh"], "go": ["clients/go/main.go", "clients/go/memstore.go", f"clients/go/{name}.mod", f"clients/go/{name}.sum"],
             "crates.io": sorted(os.path.relpath(f, HERE) for f in glob.glob(f"{HERE}/clients/rust/**", recursive=True) if os.path.isfile(f) and "/target/" not in f)}[kind]
    images = [PINS["images"][k] for k in {"npm": ["NODE_IMAGE"], "git": ["NODE_IMAGE", "RUST_IMAGE"], "go": ["GO_IMAGE"], "crates.io": ["RUST_IMAGE"]}[kind]]
    return sha(name, kind, x.get("commit") or "", system or os.uname().machine, *images, read("Dockerfile").split(b"# ---- everything together")[0], *(v for f in files for v in (f, read(f))))


def build(a):
    """One part per library in parts/, side by side; a part that is there with the same key is kept. Then the image from all parts."""
    kinds = {k: x for k, x in PINS["libraries"].items() if x.get("commit") or x["source"] != "git"}; d = f"{HERE}/parts"; os.makedirs(d, exist_ok=True); args = [x for k, v in PINS["images"].items() for x in ("--build-arg", f"{k}={v}")]
    keyed = lambda name: open(f"{d}/{name}.key").read() if os.path.isdir(f"{d}/{name}") and os.path.exists(f"{d}/{name}.key") else None
    for f in os.listdir(d):
        if f != "core" and f.removesuffix(".key") not in kinds: shutil.rmtree(f"{d}/{f}") if os.path.isdir(f"{d}/{f}") else os.remove(f"{d}/{f}")
    def part(name):
        x, key, t = kinds[name], part_key(name), time.time()
        if keyed(name) == key: return name, 0, "kept", ""
        for f in (name, f"{name}.key"): shutil.rmtree(f"{d}/{f}", ignore_errors=True) if f == name else os.path.exists(f"{d}/{f}") and os.remove(f"{d}/{f}")
        more = [y for k, v in {"LIB": name, "PACKAGE": x["package"], "COMMIT": x.get("commit"), "CORE": tools}.items() if v for y in ("--build-arg", f"{k}={v}")]
        r = docker("build", "--progress", "plain", "--target", f"part-{x['source']}", *args, *more, "-o", f"{d}/{name}", HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if not r.returncode: open(f"{d}/{name}.key", "w").write(key)
        for f in glob.glob(f"{d}/{name}/core/*"): os.replace(f, f"{d}/core/{os.path.basename(f)}")
        shutil.rmtree(f"{d}/{name}/core", ignore_errors=True)
        return name, r.returncode, f"built in {time.time() - t:.0f} s" + (", with the kept core" if "core: kept" in r.stdout else ""), r.stdout
    os.makedirs(f"{d}/all"); os.makedirs(f"{d}/core", exist_ok=True); tools = sha(PINS["images"]["RUST_IMAGE"], PINS["images"]["NODE_IMAGE"], os.uname().machine, open(f"{HERE}/clients/node/from-source.sh").read())
    with concurrent.futures.ThreadPoolExecutor(4) as pool: done = list(pool.map(part, sorted(kinds, key=lambda k: ["crates.io", "git", "npm", "go"].index(kinds[k]["source"]))))
    for name, code, what, log in done: print(f"{name}: {'FAILED' if code else what}", *([log[-6000:]] if code else []), sep="\n" if code else "", flush=True)
    if any(code for _, code, *_ in done): sys.exit(1)
    for f in sorted(glob.glob(f"{d}/core/*"), key=os.path.getmtime)[:-6]: os.remove(f)
    for name in kinds: subprocess.run(["cp", "-a", f"{d}/{name}/.", f"{d}/all/"], check=True)  # one folder: a wildcard in COPY fails on links inside a library
    code = docker("build", "--target", "clients", *args, "-t", IMAGE, HERE).returncode; shutil.rmtree(f"{d}/all"); sys.exit(code)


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
           "metrics": {"dmP50": p("dm", "latency", "p50"), "dmP99": p("dm", "latency", "p99"), "groupP50": p("group-32", "latency", "p50"), "firstP50": p("first-256", "latency", "p50"),
                       "cpuMixed": p("mixed", "cpuMsPerMessage"), "cpuDm": p("dm", "cpuMsPerMessage"), "cpuGroup": p("group-32", "cpuMsPerMessage"), "cpuFirst": p("first-256", "cpuMsPerMessage"), "peakMB": number(r.get("peakMB")), "idleMB": number(r.get("idleMB")), "connectS": number(ms / 1000) if number(ms) else None},
           "retries": number(r.get("retries")), "leaveAttempts": number(r.get("leaveAttempts")), "peakRssMB": number(r.get("peakRssMB")), "swapMB": number(r.get("swapMB")), "tmpPeakMB": number(r.get("tmpPeakMB")),
           "calibrationMs": number(r.get("calibrationMs")), "wallS": number(r.get("wallS")), "probeMaxMs": number(get("watchdog", "maxMs")), "serverLimited": [x for x in r.get("serverLimited") or [] if x in ("probe", "mixed", "dm", "group-32", "first-256")]}
    count = lambda *path: max(0, int(number(get(*path)) or 0))
    out["phases"] = {}
    for name in PHASES if isinstance(r.get("correctness"), dict) else ():
        out["phases"][name] = {"overloaded": get("prime", "empty") is False if name == "prime" else get("phases", name, "overloaded") is True, "waitedS": number(get("prime", "waitedS")) if name == "prime" else p(name, "waitedS"), "lateStartMs": p(name, "lateStartMs"), "counts": {k: count("correctness", name, k) for k in COUNTS},
                               "failedWhy": {k: v for k in REASONS if (v := count("correctness", name, "failedWhy", k))}}
    word = lambda v, known: v if v in known else None
    out["disorder"] = [{"phase": name, "stage": word(x.get("stage"), STAGES), "kind": word(x.get("kind"), analyze.KIND), "overtakenByKind": word(x.get("overtakenByKind"), analyze.KIND), "retry": x.get("retry") is True,
                        "group": str(x.get("chat"))[:1] == "g", "chat": int(number(int(str(x.get("chat"))[1:])) if str(x.get("chat"))[1:].isdigit() else 0), **{k: int(number(x.get(k)) or 0) for k in ("sender", "receiver", "planned", "arrived")}}
                       for name in PHASES for x in (get("correctness", name, "disorder") or [])[:20] if isinstance(x, dict)][:50]
    for k, name in PHASE_OF.items():
        if out["phases"].get(name, {}).get("overloaded") and not k.startswith("cpu"): out["metrics"][k] = None  # the latency of a queue says nothing about a library
    if out["phases"].get("dm", {}).get("counts", {}).get("planned", 0) < CFG["p99MinSends"]: out["metrics"]["dmP99"] = None  # the slowest 1 % of so few messages is chance
    out["serverPeakMB"], out["logLines"] = number(r.get("serverPeakMB")), {}
    for x in r.get("errors") or []:
        if isinstance(x, dict) and isinstance(x.get("text"), str): k = next((n for n in LOG_LINES if n in x["text"]), "other"); out["logLines"][k] = out["logLines"].get(k, 0) + int(number(x.get("n")) or 0)
    out["samples"] = {k: [round(float(x), 2) for x in v if number(x) is not None][:20000] for k in ("dm",) if isinstance(v := (r.get("samples") or {}).get(k), list)}
    keep = ("clientCores", "serverCores", "harnessCores", "irqCores", "stealCores", "otherCores", "longestBlockMs", "peakMB", "deliveries")
    out["load"] = {name: {k: p(name, k) for k in keep} for name in ("mixed", "dm", "group-32", "first-256")}
    return out


def total(run, *keys): return sum(p["counts"][k] for p in run["phases"].values() for k in keys)
def overloaded(run, metric=None): return [n for n, p in run.get("phases", {}).items() if p["overloaded"] and metric in (None, *(k for k, v in PHASE_OF.items() if v == n))]


def one(key, cell, a):
    """Starts a fresh test server and one client container that shares its loopback, and removes both."""
    names = ("bench-server", "bench-client"); docker("rm", "-f", *names, capture_output=True)
    hard = ["--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--ulimit", "nofile=65536:65536", "--pids-limit", "4096"]
    pin = CFG["cpus"] if a.pin else None
    spec = {**CFG["configs"][key], "n": CFG["cells"][cell]["n"], "records": a.explain, "quick": bool(getattr(a, "part", ""))}
    try:
        s = docker("run", "-d", "--name", names[0], "--network", "none", "--dns", "192.0.2.1", "--log-driver", "none", *hard, *(["--cpuset-cpus", pin["harness"]] if pin else []), server_id() or SERVER, capture_output=True)
        if s.returncode: return {"status": "server-error"}  # its message could name the image, so it is not printed
        cmd = ["run", "--name", names[1], "--network", f"container:{names[0]}", "--log-driver", "none", "--tmpfs", "/work:size=3g,mode=1777", "--tmpfs", f"/tmp:size={getattr(a, 'tmp_mb', None) or CFG['tmpMB']}m,mode=1777", *hard, IMAGE, json.dumps(spec)]
        if pin: cmd += ["--harness-cpus", pin["harness"], "--client-cpus", pin["client"]]
        try: c = docker(*cmd, stdout=subprocess.PIPE, stderr=None if a.explain else subprocess.DEVNULL, timeout=CFG["cells"][cell]["runTimeoutMinutes"] * 60)
        except subprocess.TimeoutExpired: return {"status": "run-killed"}
        try: return {**json.loads(c.stdout.strip().split("\n")[-1]), "serverPeakMB": memory_peak(s.stdout.strip())}
        except ValueError:
            oom = docker("inspect", "-f", "{{.State.OOMKilled}}", names[1], capture_output=True).stdout.strip() == "true"
            return {"status": "out-of-memory" if oom else "run-killed" if c.returncode == 137 else "client-died"}
    finally: docker("rm", "-f", *names, capture_output=True)


def memory_peak(container):
    """The highest memory use of a running container, as the kernel counted it (with file cache), or None."""
    for f in (f"/sys/fs/cgroup/system.slice/docker-{container}.scope/memory.peak", f"/sys/fs/cgroup/docker/{container}/memory.peak"):
        try: return int(open(f).read()) / 1048576
        except (OSError, ValueError): pass


def machine():
    f = {l.split(":")[0].strip(): l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if ":" in l}
    part = {"0xd49": "Neoverse N2", "0xd0c": "Neoverse N1", "0xd40": "Neoverse V1", "0xd4f": "Neoverse V2", "0xd84": "Neoverse V3"}.get(f.get("CPU part"), f"arm part {f.get('CPU part')}")
    mem = int(open("/proc/meminfo").readline().split()[1]) / 1048576
    return {"cpu": f.get("model name") or part, "cores": os.cpu_count(), "memoryGB": round(mem, 1), "arch": os.uname().machine, "kernel": os.uname().release}


def round_(a):
    if a.cell not in CFG["cells"] or "notReady" in CFG["cells"][a.cell]: sys.exit("this cell cannot run")
    libs = choice(a.libraries); names = order(configs(a.cell, libs, a.part), a.round, references(a.__dict__))
    os.makedirs(a.out, exist_ok=True); path = f"{a.out}/{a.cell}-{a.round}.json"
    res = json.load(open(path)) if a.resume and os.path.exists(path) else {"schema": 2, "cell": a.cell, "round": a.round, **({"part": a.part} if a.part else {}), "libraries": libs or "all", "pinned": a.pin, "basis": basis(a.runner, server_id()), "commit": os.environ.get("GITHUB_SHA", ""), "runnerImage": f"{os.environ.get('ImageOS', '')} {os.environ.get('ImageVersion', '')}".strip(), "machine": machine(), "runs": []}
    for at, key in list(enumerate(names))[len(res["runs"]):][: a.max or None]:
        r, again = measure(key, a)
        if a.explain and "records" in r: open(f"{a.out}/messages-{a.cell}-{a.round}-{at}-{key}.tsv.gz", "wb").write(base64.b64decode(r.pop("records")))
        if a.explain: json.dump(r, open(f"{a.out}/raw-{a.cell}-{a.round}-{at}-{key}.json", "w"), indent=1)
        c = clean(r)
        if c["status"].startswith("server-"): c["stopped"] = stopped(r)
        if again: c["repeated"] = again; print(f"{key}: repeated once, the first try stopped before the first message: {again}", flush=True)
        if a.diagnose: c["diagnose"] = diagnose(r)
        samples = c.pop("samples"); os.makedirs(f"{a.out}/samples", exist_ok=True); json.dump({"config": key, "at": at, "cpu": res["machine"]["cpu"], **samples}, open(f"{a.out}/samples/{a.cell}{a.part}-{a.round}-{at}.json", "w"))
        res["runs"].append({"config": key, "at": at, **c}); json.dump(res, open(path, "w"), indent=1)
        m = c["metrics"]; bad = {k: v for k in FAULTS if (v := total(c, k))}; over = overloaded(c)
        print(f"{at + 1:>2}/{len(names)} {key:<24} {c['status'] if c['status'] != 'ok' else 'ok' if c['correct'] else 'WRONG'} {bad or ''} {'OVERLOADED ' + ','.join(over) if over else ''} dm {m['dmP50']} group {m['groupP50']} first {m['firstP50']} cpu {m['cpuMixed']} peak {m['peakMB']} {c['wallS']} s", flush=True)
        if a.explain and r.get("why"): print("   ", r["why"][:600], flush=True)
    if len(res["runs"]) == len(names): res["noise"] = noise(res); json.dump(res, open(path, "w"), indent=1); print("noise:", "; ".join(map(words, res["noise"])) or "none")


STOPS = ("accounts without an address", "two groups with one address", "no answer", *(f"the request {x!r} failed" for x in ("info", "addresses", "groups", "extra", "usage", "records")))


def stopped(r):
    """Why a run ended because of the test server, as one of a few fixed texts."""
    why = str(r.get("why") or ""); op, colon, _ = why.partition(": ")
    return next((x for x in STOPS if x in (why, f"the request {op!r} failed" if colon else None)), "not known")


REPEAT = "two groups with one address"  # the test server found this while it made the groups, so no message was sent yet


def measure(key, a):
    """One measurement. It is repeated once, for any library, only if the test server stopped for the reason above. That recorded reason decides, never a result. Returns it too."""
    go = lambda: diagnosed(key, a) if a.diagnose else one(key, a.cell, a); r = go()
    return (go(), REPEAT) if r.get("status") == "server-error" and stopped(r) == REPEAT and not r.get("phases") else (r, None)


def diagnosed(key, a):
    """A run that keeps one line per message and lets the clients report more. Its results are not for the page. What the client prints is thrown away."""
    CFG["configs"][key]["opts"] = ["diagnose"]; keep, null = os.dup(2), os.open(os.devnull, os.O_WRONLY); os.dup2(null, 2)
    try: return one(key, a.cell, argparse.Namespace(**{**vars(a), "explain": True}))
    finally: os.dup2(keep, 2); os.close(keep); os.close(null)


def diagnose(r):
    """Why messages were lost or not sent: known texts of the libraries with their reason, and the way of each such message. Only known texts and numbers."""
    lines, rows = {}, []
    known = lambda text, without=(): next((n for n in LOG_LINES if n not in without and n in text), None)
    for x in r.get("errors") or []:
        level, _, rest = str(x.get("text")).partition(" | "); text, _, why = rest.partition(" | "); why = known(why, (known(text),)); k = f"{known(text) or 'other'}" + (f" | {why}" if why else "")
        lines[k] = lines.get(k, 0) + int(number(x.get("n")) or 0)
    if isinstance(r.get("records"), str):
        table = [l.split("\t") for l in gzip.decompress(base64.b64decode(r["records"])).decode().split("\n")]; size = {}
        for p in table: size[p[1]] = size.get(p[1], 0) + 1
        ms = lambda v: float(v) if re.fullmatch(r"-?\d+\.\d", v) else None
        for p in table:
            if len(p) == 13 and not p[12] and p[0] in PHASES: rows.append({"phase": p[0], "id": int(p[1]), "kind": p[2][:1], "sender": int(p[3]), "chat": p[4][:8], "receivers": size[p[1]], "receiver": int(p[5]), "planned": ms(p[6]), "started": ms(p[7]), "accepted": ms(p[8]), "reached": ms(p[9]), "handedOut": ms(p[10]), "times": int(p[11])})
    return {"lines": lines, "missing": rows[:2000], "confirmed": confirmed(table) if isinstance(r.get("records"), str) else {}}


def confirmed(table):
    """When sends were confirmed, by phase and number of receivers: ms from the arrival at the test server to the last hand-out and to the confirmation (median, p95),
    and how many receivers had the message before its sender had the confirmation. `again` counts receivers that got it more than once."""
    ms, by, out = lambda v: float(v) if re.fullmatch(r"-?\d+\.\d", v) else None, {}, {}
    for p in table:
        if len(p) == 13 and p[0] in PHASES: by.setdefault((p[0], p[1]), []).append(p)
    for (phase, _), ps in by.items():
        at, done = ms(ps[0][9]), ms(ps[0][8]); handed = [x for p in ps if (x := ms(p[10])) is not None]
        if at is None or done is None or not handed: continue
        n = len(ps); o = out.setdefault(f"{phase} {'1' if n == 1 else '2-31' if n < 32 else '32+'}", {"messages": 0, "receivers": 0, "early": 0, "again": 0, "hand": [], "confirm": []})
        o["messages"] += 1; o["receivers"] += n; o["hand"].append(max(handed) - at); o["confirm"].append(done - at)
        o["early"] += sum(1 for p in ps if (x := ms(p[12])) is not None and x < done); o["again"] += sum(1 for p in ps if int(p[11]) > 1)
    q = lambda v: [round(sorted(v)[int(f * (len(v) - 1))], 1) for f in (0.5, 0.95)]
    return {k: {**o, "hand": q(o["hand"]), "confirm": q(o["confirm"])} for k, o in out.items()}


# ---- judge ------------------------------------------------------------------
def references(res):
    """How often the reference runs in a round: twice, but once with 500 connections and in the quick check, to save time."""
    return 1 if res.get("part") else CFG["cells"].get(res.get("cell"), {}).get("references", 2)


def ref_runs(res): return [r for r in res["runs"] if r["config"] == CFG["reference"] and r["status"] == "ok"]


def valid(res):
    """Whether a round can count: nothing outside the libraries stopped it, and the reference finished. What the libraries themselves did plays no part."""
    return len(ref_runs(res)) == references(res) and not any(x["status"].startswith("server-") or x["status"] == "run-killed" for x in res["runs"])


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
        if n := total(r, "lostInServer"): add("lostInServer", r["config"], n)
    cal = [r["calibrationMs"] for r in res["runs"] if r["calibrationMs"]]
    if cal and max(cal) / min(cal) > lim["calibrationSpread"]: add("coreSpeed", value=max(cal) / min(cal))
    refs = ref_runs(res)
    if len(refs) < references(res): add("referenceMissing")
    elif len(refs) == 1: pass  # nothing to compare it with
    else:
        for k, limit in (("cpuMixed", lim["referenceCpu"]), ("dmP50", lim["referenceLatency"]), ("groupP50", lim["referenceLatency"])):
            if any(overloaded(r, k) or r["metrics"][k] is None for r in refs): continue  # shown as overloaded, not as noise
            x = sorted(r["metrics"][k] for r in refs)
            if x[1] / x[0] > limit: add("reference:" + k, value=x[1] / x[0])
    return why


def words(x):
    """One reason of noise() in words."""
    text = {"stealCores": "the host gave {v} cores to others", "otherCores": "other programs used {v} cores", "serverBusy": "the test server was busy", "serverFault": "the test server failed", "lostInServer": "{v} messages reached the test server and were not handed out", "coreSpeed": "the speed of a core varied by a factor of {v}",
            "referenceMissing": "the reference did not finish", **{f"reference:{k}": f"the two reference runs differ by a factor of {{v}} in \"{METRICS[k][0]}\"" for k in METRICS}}[x["code"]].format(v=x["value"])
    return f"{x['config']}: {text}" if x["config"] else text


def ratios(res):
    """{config: {metric: value / mean of the reference runs of the same round}}. Without the metrics of a phase in which either was overloaded."""
    refs, out = ref_runs(res), {}
    if not refs: return {}
    good = lambda r, k: r["metrics"][k] is not None and not overloaded(r, k)
    base = {k: statistics.geometric_mean([r["metrics"][k] for r in refs]) for k in METRICS if all(good(r, k) for r in refs)}
    for r in res["runs"]:
        if r["status"] == "ok" and r["config"] != CFG["reference"]: out[r["config"]] = {k: r["metrics"][k] / base[k] for k in base if good(r, k)}
    return out


def spread(v, digits=2):
    if not v: return "–"
    f = lambda x: f"{x:,.{digits}f}"
    return f(statistics.median(v)) + (f" ({f(min(v))}–{f(max(v))})" if len(v) > 1 else "")


def table(rounds, names):
    rs = [ratios(r) for r in rounds]
    def cell(c, k):
        over = sum(any(overloaded(x, k) for x in r["runs"] if x["config"] == c) for r in rounds); v = [r[c][k] for r in rs if k in r.get(c, {})]
        text = ("1" if any(x["metrics"][k] is not None for r in rounds for x in ref_runs(r)) else "–") if c == CFG["reference"] else spread(v)
        return text if not over else "overloaded" if over == len(rounds) or not v and c != CFG["reference"] else f"{text}, overloaded in {over} of {len(rounds)}"
    out = ["| | " + " | ".join(t for t, _, _ in METRICS.values()) + " |", "|---|" + "---|" * len(METRICS)]
    return out + [f"| {c} | " + " | ".join(cell(c, k) for k in METRICS) + " |" for c in names]


def load(d):
    rounds = [json.load(open(f)) for f in sorted(glob.glob(f"{d}/**/*.json", recursive=True)) if not os.path.basename(f).startswith("raw-")]
    return sorted((r for r in rounds if r.get("schema") == 2 and "noise" in r), key=lambda r: r["round"])


def reference_gap(rounds):
    """How far the two reference runs of a round lie apart, as (median, highest) factor over rounds and main metrics."""
    x = [max(p) / min(p) for q in rounds if len(ref_runs(q)) == 2 for k in ("cpuMixed", "dmP50", "groupP50", "peakMB") for p in [[r["metrics"][k] for r in ref_runs(q)]] if None not in p and not any(overloaded(r, k) for r in ref_runs(q))]
    return (statistics.median(x), max(x)) if x else None


def against(rounds, new, old):
    """Two builds, compared directly inside each round and not through the reference: [(size, runtime, metric, ratio, low, high, rounds)]. The ratio is the geometric mean over the rounds, low and high are its 95% range.
    A round counts for a metric when neither of the two was overloaded there."""
    out = []
    for cell in sorted({r["cell"] for r in rounds}, key=lambda c: CFG["cells"][c]["n"]):
        for rt in ("node", "bun"):
            pairs = [p for r in rounds if r["cell"] == cell for p in [[next((x for x in r["runs"] if x["config"] == f"{b}-{rt}" and x["status"] == "ok"), None) for b in (new, old)]] if None not in p]
            for k in METRICS:
                v = [a["metrics"][k] / b["metrics"][k] for a, b in pairs if a["metrics"][k] and b["metrics"][k] and not overloaded(a, k) and not overloaded(b, k)]
                if len(v) > 2: g, h = statistics.geometric_mean(v), 1 + half_range(v); out.append((cell, rt, k, g, g / h, g * h, len(v)))
    return out


def versus(rounds):
    """The new build against the one before it. What got worse comes first: more than bench.json counts as the same, and outside the range that chance explains."""
    text, have = [], {x["config"] for r in rounds for x in r["runs"]}; pc = lambda x: f"{100 * x - 100:+.1f} %"
    for new, old in CFG["compare"]:
        if not any({f"{new}-{rt}", f"{old}-{rt}"} <= have for rt in ("node", "bun")): continue
        rows = against(rounds, new, old); S = 1 + CFG["same"]; worse = sorted((x for x in rows if x[3] > S and x[4] > 1), key=lambda x: -x[3]); better = sorted((x for x in rows if x[3] < 1 / S and x[5] < 1), key=lambda x: x[3])
        opts = lambda b: next((c.get("opts") for k, c in CFG["configs"].items() if k.rsplit("-", 1)[0] == b), None) or ["defaults"]
        if not rows: text += [f"## {new} against {old}", "", "Too few rounds to say anything: at least 3 of one size are needed.", ""]; continue
        def lines(rows): return ["| | | | Change | 95% range | Rounds |", "|---|---|---|---|---|---|"] + [f"| {CFG['cells'][c]['n']} | {rt} | {METRICS[k][0]} | {pc(g)} | {pc(lo)} to {pc(hi)} | {n} |" for c, rt, k, g, lo, hi, n in rows]
        text += [f"## {new} against {old}", "", f"Compared directly in the same rounds. Settings: {', '.join(opts(new))} against {', '.join(opts(old))}. Up to {100 * CFG['same']:g} % counts as the same.", ""]
        text += [f"**Worse: {len(worse)} of {len(rows)} values**", "", *(lines(worse) if worse else ["None."]), ""]
        faults = []
        for cell in sorted({r["cell"] for r in rounds}, key=lambda c: CFG["cells"][c]["n"]):
            for rt in ("node", "bun"):
                a, b = ([x for r in rounds if r["cell"] == cell for x in r["runs"] if x["config"] == f"{y}-{rt}"] for y in (new, old)); at = f"{CFG['cells'][cell]['n']}, {rt}"
                if not a or not b: continue
                faults += [f"- {at}: {k} {i} against {j}" for k in FAULTS if (i := sum(total(x, k) for x in a)) > (j := sum(total(x, k) for x in b))]
                faults += [f"- {at}: overloaded in {i} runs against {j}" for i, j in [[sum(bool(overloaded(x)) for x in y) for y in (a, b)]] if i > j] + [f"- {at}: {i} runs broke off against {j}" for i, j in [[sum(x["status"] != "ok" for x in y) for y in (a, b)]] if i > j]
        text += ["**More faults:**" if faults else "No kind of message fault got more.", "", *faults, ""]
        text += [f"**Better: {len(better)} of {len(rows)} values**", "", *(lines(better) if better else ["None."]), "", "<details><summary>All values</summary>", "", *lines(rows), "", "</details>", ""]
    return text


def report(a):
    rounds = load(a.dir)
    if not rounds: sys.exit("no complete rounds")
    text, ref = [f"# {CFG['name']}: {CFG['subtitle']}", "", *versus([r for r in rounds if valid(r)])], CFG["reference"]
    for cell in sorted({r["cell"] for r in rounds}):
        rs = sorted((r for r in rounds if r["cell"] == cell), key=lambda r: r["round"]); names = [c for c in CFG["configs"] if any(r["config"] == c for q in rs for r in q["runs"])]; quiet = [r for r in rs if not r["noise"]]
        text += [f"## {CFG['cells'][cell]['n']} connections", "", f"{len(rs)} complete rounds, {len(rs) - len(quiet)} of them marked noisy. Machines: " + ", ".join(sorted({r['machine']['cpu'] + ' x' + str(r['machine']['cores']) for r in rs})) + ".", "",
                 f"**Compared with {ref} in the same round.** Below 1 is less time, CPU or memory. Median over all rounds, lowest and highest in brackets.", "", *table(rs, names), ""]
        if all(x["metrics"]["dmP99"] is None for r in rs for x in ref_runs(r)): text += [f"No p99 at this size: the direct phase has fewer than {CFG['p99MinSends']:,} messages, so the slowest 1 % would be chance.", ""]
        if quiet and len(quiet) < len(rs): text += ["The same, from the quiet rounds only:", "", *table(quiet, names), ""]
        text += ["**Messages**, all rounds together. A message counts once per receiver. These counts are complete, also for overloaded phases.", "",
                 "| | Runs | Runs that broke off | Expected | Received | after a retry | Lost | Not sent: the library gave an error | Not finished | Doubled | Unreadable at first | Out of order | Downloads failed | Wrong content |", "|---|" + "---|" * 13]
        for c in names:
            x = [r for q in rs for r in q["runs"] if r["config"] == c]; f = lambda *k: f"{sum(total(r, *k) for r in x):,}"; bad = [r["status"] for r in x if r["status"] != "ok"]
            text.append(f"| {c} | {len(x)} | {', '.join(bad) or 0} | {f('expected')} | {f('received')} | {f('receivedAfterRetry')} | {f('lost')} | {f('notSent')} | {f('notFinished')} | {f('duplicated')} | {f('undecryptable')} | {f('outOfOrder')} | {f('downloadFailed', 'mediaMissing', 'mediaUnfinished')} | {f('wrongPayload', 'wrongHash', 'unexpectedReceiver')} |")
        for c in names:
            for name in PHASES:
                x = [r["phases"][name] for q in rs for r in q["runs"] if r["config"] == c and name in r["phases"]]; why = {k: n for k in REASONS if (n := sum(p["failedWhy"].get(k, 0) for p in x))}; over = sum(p["overloaded"] for p in x)
                if over: text += ["" , f"{c} was **overloaded** in the phase {name} in {over} of {len(x)} runs: its queue was not empty after {WORK['overload']['drainLimitS']} s, or sends started more than {WORK['overload']['lateStartMs'] / 1000:g} s late. No latency and no ratio is shown for it."]
                if why: text += ["", f"{c}, phase {name}: sends that failed, by reason: " + ", ".join(f"{k} {n:,}" for k, n in why.items()) + "."]
        text += ["", "<details><summary>Absolute values. They depend on the machine of each job; compare the ratios instead.</summary>", "", "| | " + " | ".join(f"{t}, {u}" for t, u, _ in METRICS.values()) + " |", "|---|" + "---|" * len(METRICS)]
        for c in names:
            x = [r["metrics"] for q in rs for r in q["runs"] if r["config"] == c and r["status"] == "ok"]
            text.append(f"| {c} | " + " | ".join(spread([m[k] for m in x if m[k] is not None], d) for k, (_, _, d) in METRICS.items()) + " |")
        text += ["", "<details><summary>Memory, /tmp, CPU and log lines of the runs</summary>", "", "| | Client CPU per message, mixed, ms | Client peak, MB | Test server peak with file cache, MB | /tmp peak, MB | Lines logged as warning or error, all runs |", "|---|" + "---|" * 5]
        for c in names:
            x = [r for q in rs for r in q["runs"] if r["config"] == c]; f = lambda v, d=0: spread([y for y in v if y is not None], d); lines = {}
            for r in x:
                for k, n in r.get("logLines", {}).items(): lines[k] = lines.get(k, 0) + n
            text.append(f"| {c} | {f([r['metrics']['cpuMixed'] for r in x], 2)} | {f([r['metrics']['peakMB'] for r in x])} | {f([r.get('serverPeakMB') for r in x])} | {f([r.get('tmpPeakMB') for r in x], 1)} | {', '.join(f'{k}: {n:,}' for k, n in lines.items()) or 'none'} |")
        text += ["", "</details>"]
        gap = reference_gap(rs)
        text += ["", "</details>", "", f"The reference runs twice in each round. Its two runs differ by {100 * gap[0] - 100:.0f} % in the median (highest {100 * gap[1] - 100:.0f} %); smaller differences between libraries mean nothing." if gap else "", ""]
        text += [f"- round {r['round']}: {'; '.join(map(words, r['noise'][:4]))}" + (f" and {len(r['noise']) - 4} more" if len(r["noise"]) > 4 else "") for r in rs if r["noise"]] + [""]
    halts = [(r, x) for r in rounds for x in r["runs"] if x["status"].startswith("server-")]
    if halts: text += [f"**Runs that ended because of the test server: {len(halts)} of {sum(len(r['runs']) for r in rounds)}.**", ""] + [f"- {r['cell']}, round {r['round']}, {x['config']}: {x.get('stopped', 'not known')}" for r, x in halts] + [""]
    twice = [(r, x) for r in rounds for x in r["runs"] if x.get("repeated")]
    if twice: text += [f"**Measurements repeated once, because the test server stopped before the first message: {len(twice)}.**", ""] + [f"- {r['cell']}, round {r['round']}, {x['config']}: {x['repeated']}" for r, x in twice] + [""]
    text = "\n".join(text); print(text)
    if a.out: open(a.out, "w").write(text)


# ---- check ------------------------------------------------------------------
def check(a):
    """Everything that must agree with versions.json and bench.json. Fails loudly."""
    bad, read = [], lambda p: open(f"{HERE}/{p}").read()
    for name, x in PINS["libraries"].items():
        if x["source"] == "npm":
            d = f"clients/node/libs/{name}"; lock = json.loads(read(f"{d}/package-lock.json"))["packages"]
            if json.loads(read(f"{d}/package.json"))["dependencies"] != (want := {x["package"]: x["version"], **x.get("with", {})}) or any(lock.get(f"node_modules/{p}", {}).get("version") != v for p, v in want.items()): bad.append(f"{name}: package files")
            if any(k and "integrity" not in v for k, v in lock.items()): bad.append(f"{name}: a package without checksum")
        elif x["source"] == "git":  # only a full commit of one public repository, and nothing is measured without it
            if x["url"] != "https://github.com/WhiskeySockets/Baileys" or not re.fullmatch(r"[a-z0-9.-]+", name) or not (x["commit"] is None or re.fullmatch(r"[0-9a-f]{40}", x["commit"])): bad.append(f"{name}: source")
            bad += [f"{k}: switched on without a commit" for k, c in CFG["configs"].items() if c["lib"] == name and "notReady" not in c and not x["commit"]]
            bad += [f"{k}: not marked as unreleased" for k, c in CFG["configs"].items() if c["lib"] == name and not c.get("upcoming")]
        elif x["source"] == "go" and f"\t{x['package']} {x['version']}\n" not in read(f"clients/go/{name}.mod"): bad.append(f"{name}: go.mod")
        elif x["source"] == "crates.io" and (f'{x["package"]} = "={x["version"]}"' not in read("clients/rust/Cargo.toml") or f'name = "{x["package"]}"\nversion = "{x["version"]}"' not in read("clients/rust/Cargo.lock")): bad.append(f"{name}: cargo files")
    bad += [f"{k}: image without digest" for k, v in PINS["images"].items() if "@sha256:" not in v]
    bad += [f"{k}: a setting without a text on the page" for k in {o for c in CFG["configs"].values() for o in c.get("opts", [])} | {o for v in CFG["settings"].values() for o in v} if f'"{k}":' not in read("site/index.html")] + [f"{k}: settings" for k, x in PINS["libraries"].items() if x["package"] not in CFG["settings"]]
    bad += [f"{k}: unknown library" for k, c in CFG["configs"].items() if c["lib"] not in PINS["libraries"] and "notReady" not in c]
    bad += [f"{k}: its optional module and its settings differ" for k, c in CFG["configs"].items() if c["lib"] in PINS["libraries"] and ("with" in PINS["libraries"][c["lib"]]) != ("native-module" in c.get("opts", []))]
    bad += [f"compare: {b}" for p in CFG["compare"] for b in p if f"{b}-node" not in CFG["configs"]] + [f"{k}: chosen by the name of a library on the page" for k, c in CFG["configs"].items() if c.get("extra") in {x["lib"] for x in CFG["configs"].values() if "extra" not in x}]
    S = CFG["server"]
    if not (re.fullmatch(r"[0-9a-f]{40}", S["commit"]) and re.fullmatch(r"[0-9a-f]{64}", S["sha256"]) and all(re.fullmatch(r"sha256:[0-9a-f]{64}", i) for i in S["image"]) and S["hostKey"].startswith("github.com ssh-ed25519 ")): bad.append("the pins of the test server")
    for f in glob.glob(f"{HERE}/.github/workflows/*"):
        y = open(f).read(); on = re.search(r"^on:\n((?:[ #].*\n|\n)+)", y, re.M).group(1)
        if set(re.findall(r"^  (\w+):", on, re.M)) - {"workflow_dispatch", "schedule"}: bad.append(f"{f}: trigger")
        if any(not re.search(r"@[0-9a-f]{40}( |$)", u) for u in re.findall(r"uses: (.*)", y)): bad.append(f"{f}: action without commit")
        jobs = y.split("\njobs:\n")[1]
        if jobs.count("runs-on:") != jobs.count("timeout-minutes:"): bad.append(f"{f}: job without timeout")
        if re.findall(r"^permissions:.*\n(?:  .*\n)+", y, re.M) != ["permissions:\n  contents: read\n"]: bad.append(f"{f}: permissions")
        for name, job in re.findall(r"^  (\w+):\n((?:    .*\n|\n|  #.*\n)*)", jobs + "\n", re.M):  # only the job that deploys the page may write, and it has no code, no secret and no server
            if name == "deploy" and (re.findall(r"^    permissions:\n((?:      .*\n)+)", job, re.M) != ["      pages: write\n      id-token: write\n"] or "run:" in job or "secrets." in job or job.count("uses:") != 1): bad.append(f"{f}: deploy job")
            if name == "page" and re.findall(r"^    permissions:\n((?:      .*\n)+)", job, re.M) != ["      contents: read\n      actions: read # the rounds of earlier runs\n"]: bad.append(f"{f}: page job")
            if name not in ("deploy", "page") and "permissions:" in job: bad.append(f"{f}: {name} has permissions of its own")
            if name == "again" and ("    environment: benchmark\n" not in job or "github.ref == 'refs/heads/main'" not in job or not job.rstrip().split("\n\n")[0].endswith("    steps: *round")): bad.append(f"{f}: the second wave must take the steps of the first one")
            if name != "round" and "secrets." in job: bad.append(f"{f}: {name} reads a secret")
            if name == "round" and (re.findall(r"secrets\.\w+", job) != ["secrets.TEST_SERVER_KEY"] or "    environment: benchmark\n" not in job or "github.ref == 'refs/heads/main'" not in job or not 0 < job.find("bench.py server") < job.find("clients.tar.zst")): bad.append(f"{f}: the server's key must be used once, on main, before the clients are on the machine")
        for r in re.findall(r"runs-on: (.*)", jobs):
            if r not in CFG["runners"]["allowed"] and r != "${{ needs.plan.outputs.runner }}": bad.append(f"{f}: runner {r}")
        if "needs.plan.outputs.runner" in jobs and json.dumps(CFG["runners"]["allowed"], separators=(",", ":")) not in y: bad.append(f"{f}: runner list differs from bench.json")
    print("\n".join(bad) or "ok"); sys.exit(bool(bad))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(required=True)
    q = s.add_parser("check"); q.set_defaults(f=check)
    q = s.add_parser("plan"); q.set_defaults(f=plan); q.add_argument("--runner", default=CFG["runners"]["default"]); q.add_argument("--cell", default="all"); q.add_argument("--libraries", default="all"); q.add_argument("--rounds", type=int, default=CFG["rounds"]["default"]); q.add_argument("--first", type=int, default=0, help="number of this run, so that later runs go on with the rotation")
    q = s.add_parser("build"); q.set_defaults(f=build)
    q = s.add_parser("server"); q.set_defaults(f=server)
    q = s.add_parser("pin"); q.set_defaults(f=pin); q.add_argument("library"); q.add_argument("version")
    q = s.add_parser("round"); q.set_defaults(f=round_); q.add_argument("--runner", default=CFG["runners"]["default"]); q.add_argument("--cell", default=CFG["defaultCell"]); q.add_argument("--libraries", default="all"); q.add_argument("--round", type=int, default=0); q.add_argument("--part", default="", choices=("", "node", "bun"), help="the quick check of one runtime: shorter phases, the reference once"); q.add_argument("--out", default="out"); q.add_argument("--no-pin", dest="pin", action="store_false"); q.add_argument("--resume", action="store_true", help="go on with a round that was stopped"); q.add_argument("--max", type=int, default=0, help="stop after so many runs"); q.add_argument("--explain", action="store_true", help="keep raw results and one line per message, and print errors; for your own machine only"); q.add_argument("--diagnose", action="store_true", help="name the reasons for lost and failed messages; never for the page"); q.add_argument("--tmp-mb", type=int, help="another size for /tmp")
    q = s.add_parser("processor"); q.set_defaults(f=processor)
    q = s.add_parser("place"); q.set_defaults(f=place); q.add_argument("--wave", required=True); q.add_argument("--name", required=True); q.add_argument("--round", type=int, required=True); q.add_argument("--need", type=int, required=True)
    q = s.add_parser("more"); q.set_defaults(f=more); q.add_argument("dir"); q.add_argument("--libraries", default="all"); q.add_argument("--jobs", required=True)
    q = s.add_parser("report"); q.set_defaults(f=report); q.add_argument("dir"); q.add_argument("--out")
    a = p.parse_args(); a.f(a)
