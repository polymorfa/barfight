#!/usr/bin/env python3
"""One run: one library, all connections in one process, against the test server on this machine.
Runs inside the client container (see bench.py) and prints one JSON object, the result, as its last line.

usage: run.py '{"lib": "zapo", "runtime": "node", "n": 200}' [--harness-cpus 0 --client-cpus 1-3]
"""
import argparse, base64, gzip, json, os, shutil, socket, subprocess, sys, threading, time, urllib.request

import analyze, probe, procstat, schedule

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONTROL = "http://127.0.0.1:8080/control"
W = json.load(open(f"{APP}/harness/workload.json"))
NATIVE = ("whatsmeow", "hypermeow", "whatsapp-rust")


class Stop(Exception):
    """The run ended early for a reason that belongs in the result."""

    def __init__(self, status, why=""):
        super().__init__(why); self.status = status


def cpus(text):
    out = set()
    for p in text.split(","):
        a, _, b = p.partition("-"); out |= set(range(int(a), int(b or a) + 1))
    return out


def server(op, timeout=60, **o):
    r = urllib.request.Request(CONTROL, json.dumps({"op": op, **o}).encode(), {"content-type": "application/json"})
    try: return json.load(urllib.request.urlopen(r, timeout=timeout))
    except (OSError, ValueError) as e: raise Stop("server-error", f"{op}: {e}")


class Client:
    def __init__(self, run):
        cell, info = run.cell, run.info
        self.events, self.cond, self.count, self.beats, self.log = [], threading.Condition(), {}, 0, f"{run.dir}/client.log"
        cfg = {"lib": cell["lib"], "url": info["chat"], "control": CONTROL, "host": info["chat"].split("/")[2], "key": info["key"], "mediaPort": info["media"], "caPem": f"{run.dir}/ca.pem",
               "n": cell["n"], "offset": 0, "count": cell["n"], "concurrency": W["connectConcurrency"], "prime": f"{run.dir}/prime.tsv", "main": f"{run.dir}/main.tsv",
               "log": self.log, "pool": f"{APP}/pool", "readShare": W["readShare"], "opts": cell.get("opts", []), "tmp": f"{run.dir}/store", "leak": cell.get("leak", False)}
        env = {"PATH": os.environ["PATH"], "HOME": run.dir, "BENCH_MEDIA_PORT": str(info["media"]), "NODE_EXTRA_CA_CERTS": cfg["caPem"]}
        if cell["lib"] in NATIVE: argv = [f"{APP}/bin/{cell['lib']}"]
        else:
            package = "zapo-js" if cell["lib"].startswith("zapo") else "baileys"
            cfg["kind"], cfg["path"] = package.split("-")[0], f"{APP}/clients/node/libs/{cell['lib']}/node_modules/{package}"
            argv = [cell.get("runtime", "node"), "--expose-gc", "-r", f"{APP}/clients/node/guard.cjs", f"{APP}/clients/node/client.mjs"]
        json.dump(cfg, open(f"{run.dir}/client.json", "w"))
        self.err = open(f"{run.dir}/client.err", "w+")
        pin = (lambda: os.sched_setaffinity(0, run.client_cpus)) if run.client_cpus else None
        self.p = subprocess.Popen(argv + [f"{run.dir}/client.json"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, text=True, env=env, cwd=run.dir, preexec_fn=pin)
        self.pid = self.p.pid
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for l in self.p.stdout:
            try: o = json.loads(l)
            except ValueError: continue
            with self.cond:
                if o["ev"] == "count": self.count = o; self.beats += 1
                else: self.events.append(o)
                self.cond.notify_all()
        with self.cond: self.events.append({"ev": "exit"}); self.cond.notify_all()

    def send(self, **o):
        try: self.p.stdin.write(json.dumps(o) + "\n"); self.p.stdin.flush()
        except (BrokenPipeError, ValueError): raise Stop("client-died", self.why())

    def why(self):
        self.err.flush(); tail = open(self.err.name, errors="replace").read()[-800:]
        return f"{[e.get('message') for e in self.events if e['ev'] == 'error']} exit={self.p.poll()} {tail}"

    def wait(self, ev, timeout, run):
        end = time.time() + timeout
        with self.cond:
            while True:
                for i, e in enumerate(self.events):
                    if e["ev"] == ev: return self.events.pop(i)
                    if e["ev"] in ("exit", "error"): raise Stop("client-died", self.why())
                if run.abort: raise Stop(*run.abort)
                if time.time() > end: raise Stop("timeout", f"no '{ev}' in {timeout} s; {self.why()}")
                self.cond.wait(0.25)


class Run:
    def __init__(self, cell, client_cpus):
        self.cell, self.client_cpus, self.dir = cell, client_cpus, "/work"
        self.abort, self.samples, self.sampling, self.client, self.watch, self.oldest, self.tmp = None, [], True, None, None, 0, 0

    def stop(self, status, why=""): self.abort = self.abort or (status, why)

    def wait_for_server(self):
        for _ in range(200):
            try: socket.create_connection(("127.0.0.1", 8080), 0.5).close(); return
            except OSError: time.sleep(0.05)
        raise Stop("server-error", "no answer")

    def health(self):
        w = W["watchdog"]
        while self.sampling:
            try: ms = server("usage", timeout=w["limitMs"] / 1000)["oldestRequestMs"]
            except Stop: return self.stop("server-stalled", "no answer") if self.sampling else None
            self.oldest = max(self.oldest, ms)
            if ms > w["limitMs"]: return self.stop("server-stalled", f"a request waited {ms} ms")
            time.sleep(w["everyMs"] / 1000)

    def sample(self):
        low = 0
        while self.sampling:
            t, u, m = time.time(), procstat.usage(self.client.pid), procstat.memory()
            if u: self.samples.append((t * 1000, u["privateMB"], u["rssMB"]))
            disk = os.statvfs("/tmp"); self.tmp = max(self.tmp, (disk.f_blocks - disk.f_bfree) * disk.f_frsize / 1048576)
            low = low + 1 if m["freePct"] < W["minFreeMemoryPct"] else 0
            if low >= 4: self.stop("out-of-memory", f"{m['freePct']:.0f} % of memory left")
            time.sleep(max(0.02, 0.25 - (time.time() - t)))

    def snap(self):
        own = [procstat.usage(p) for p in (os.getpid(), self.watch.p.pid)]
        return {"t": time.time() * 1000, "client": procstat.usage(self.client.pid) or {"cpuMs": 0, "privateMB": 0, "rssMB": 0}, "machine": procstat.machine(), "server": server("usage"), "ownMs": sum(u["cpuMs"] for u in own if u)}

    def check(self):
        if self.abort: raise Stop(*self.abort)
        if self.client.p.poll() is not None: raise Stop("client-died", self.client.why())

    def sleep_until(self, epoch_ms):
        while (left := epoch_ms / 1000 - time.time()) > 0: self.check(); time.sleep(min(left, 0.2))

    def drain(self, queue):
        """Waits until the queue is empty, at most the fixed limit of workload.json. The limit is the same for every library and size."""
        time.sleep(0.5); start = time.time() - 0.5; limit = W["overload"]["drainLimitS"]  # the client writes its log every 0.25 s
        while not (done := queue.empty(self.client.beats)) and time.time() - start < limit: self.check(); time.sleep(0.1)
        took = time.time() - start
        return {"empty": done, "waitedS": round(took, 1)}

    def collect(self):
        self.client.send(op="gc"); self.client.wait("gc", 60, self); time.sleep(0.5)

    def go(self, res):
        cell, n = self.cell, self.cell["n"]
        groups, prime, phases = schedule.phases(W, n, schedule.spec(W, n, cell.get("quick"))); schedule.write(f"{self.dir}/prime.tsv", prime)
        for name, _, _, ev in phases: schedule.write(f"{self.dir}/main-{name}.tsv", ev)
        self.wait_for_server(); self.info = server("info"); open(f"{self.dir}/ca.pem", "w").write(self.info["ca"])
        w = W["watchdog"]; self.watch = probe.Watch(self.info["chat"], w["everyMs"], w["limitMs"], lambda: self.stop("server-stalled", "the probe could not log in"))
        client = self.client = Client(self)
        for f in (self.health, self.sample): threading.Thread(target=f, daemon=True).start()
        client.wait("started", 60, self); base = self.snap()
        r = client.wait("ready", 60 + n * 1.5, self); a = self.snap()
        res["connect"] = {"wallMs": round(r["wallMs"]), "p50Ms": round(r["p50Ms"], 1), "cpuMsPerConnection": (a["client"]["cpuMs"] - base["client"]["cpuMs"]) / n}
        phones = [x.split("@")[0].split(":")[0] for x in r["accounts"]]
        ids = server("addresses", accounts=phones)["addresses"]
        if None in ids or len(set(ids)) != n: raise Stop("server-error", "accounts without an address")
        time.sleep(W["settleSeconds"]); self.collect(); res["idleMB"] = self.snap()["client"]["privateMB"]
        jids = server("groups", groups=[{"name": f"bench {j}", "members": [phones[m] for m in x["members"]], "extra": x["synthetic"]} for j, x in enumerate(groups)])["groups"]
        if len(set(jids)) != len(groups): raise Stop("server-error", "two groups with one address")
        client.send(op="plan", ids=ids, groups=jids, extra=server("extra", count=len(groups))["accounts"]); client.wait("planned", 30, self)
        log = analyze.Log([client.log]); queue = analyze.Queue(log, W["overload"]["stallBeats"])

        def mark(name): client.send(op="mark", name=name); return client.wait("mark", 90 + W["overload"]["drainLimitS"], self)
        t0 = prime0 = time.time() * 1000 + 500
        client.send(op="go", phase="prime", t0=t0); self.sleep_until(t0 + prime[-1][1]); queue.expect(prime, groups); before = primed = self.drain(queue); self.collect()
        retries, spans = server("usage", reset=True)["retries"], []
        for name, warm, length, ev in phases:
            shutil.copy(f"{self.dir}/main-{name}.tsv", f"{self.dir}/main.new"); os.replace(f"{self.dir}/main.new", f"{self.dir}/main.tsv")
            t0 = time.time() * 1000 + 300
            client.send(op="go", phase="main", t0=t0)
            self.sleep_until(t0 + warm); mark("start"); retries += server("usage", reset=True)["retries"]; w0 = self.snap()
            self.sleep_until(t0 + warm + length); queue.expect(ev, groups)
            if name == "first-256": wait = self.drain(queue)  # few and large sends: all their work belongs to them
            w1 = self.snap(); load = server("usage", reset=True); retries += load["retries"]; m = mark("end")
            if name != "first-256": wait = self.drain(queue)
            spans.append((name, t0, warm, warm + length, ev, w0, w1, m, load, {**wait, "carried": not before["empty"]})); before = wait
        time.sleep(1.2)  # late duplicates
        client.send(op="finish"); f = client.wait("finished", 120, self); self.sampling = False
        res["runtime"], res["retries"], res["problems"] = f["runtime"], retries, sum(p["n"] for p in f["problems"] if p["k"].startswith(("error", "un")))
        res["errors"] = [{"text": analyze.tidy(p["k"]), "n": p["n"]} for p in f["problems"][:40]]
        blocked = f["network"].get("blocked") or 0
        log.read(); log.server(server("records", timeout=60)["records"], {p: i for i, p in enumerate(phones)})
        waits = [primed] + [x[-1] for x in spans]; quiet = [any(w["empty"] for w in waits[k:]) for k in range(len(waits))]  # a later empty queue settles the earlier phases too
        res["correctness"] = {"prime": analyze.judge(prime, groups, log, quiet[0])}; res["prime"], res["phases"] = primed, {}; limited, lim = [], W["serverLimits"]
        table = list(analyze.rows("prime", prime, groups, log, prime0))
        for (name, t0, a_ms, b_ms, ev, w0, w1, m, load, wait), calm in zip(spans, quiet[1:]):
            table += analyze.rows(name, ev, groups, log, t0)
            res["correctness"][name] = analyze.judge(ev, groups, log, calm)
            late = min(analyze.late_start(ev, log, t0, b_ms), 1e9)
            wall = w1["t"] - w0["t"]; got = max(1, analyze.rates(log, t0, a_ms, w1["t"] - t0 if name == "first-256" else b_ms)["deliveries"])
            d = lambda part, key: w1[part][key] - w0[part][key]
            cpu, srv, own = d("client", "cpuMs"), d("server", "cpuMs"), w1["ownMs"] - w0["ownMs"]
            x = res["phases"][name] = {"overloaded": wait["carried"] or not wait["empty"] or late > W["overload"]["lateStartMs"], **wait, "lateStartMs": round(late, 1),
                "deliveries": got, "cpuMsPerMessage": cpu / got, "clientCores": cpu / wall, "serverCores": srv / wall, "harnessCores": own / wall, "irqCores": d("machine", "irq") * 1000 / wall,
                "stealCores": d("machine", "steal") * 1000 / wall, "otherCores": max(0, (d("machine", "busy") * 1000 - cpu - srv - own) / wall), "peakMB": max((s[1] for s in self.samples if w0["t"] <= s[0] <= w1["t"]), default=None),
                "longestBlockMs": m.get("longestTimerGapMs"), "server": {"timerLateP99Ms": load["timerLateP99Ms"], "requestP99Ms": load["requestP99Ms"]}, "latency": (times := analyze.latency(ev, groups, log, t0, a_ms, b_ms))["messages"]}
            if name == "dm": res["samples"] = {"dm": [round(v, 2) for v in times["all"]]}  # every direct message, so that the slowest 1% can also be looked at over all rounds
            if load["timerLateP99Ms"] > lim["timerLateP99Ms"] or load["requestP99Ms"] > lim["requestP99Ms"] or x["serverCores"] > lim["coresShare"]: limited.append(name)
        if cell.get("records"): res["records"] = base64.b64encode(gzip.compress("\n".join(table).encode())).decode()
        res["peakMB"], res["peakRssMB"] = max(s[1] for s in self.samples), max(s[2] for s in self.samples)
        res["serverLimited"] = limited; res["tmpPeakMB"] = round(self.tmp, 1)
        return blocked

    def close(self):
        self.sampling = False
        if self.watch: self.watch.stop()
        if self.client and self.client.p.poll() is None: self.client.p.kill()


def run(cell, client_cpus):
    began, refused = time.time(), procstat.refused()
    if client_cpus:
        mine = os.sched_getaffinity(0); os.sched_setaffinity(0, client_cpus)
    res = {"cell": cell, "status": "ok", "calibrationMs": procstat.calibrate(), "swapMB": -procstat.memory()["swapMB"]}
    if client_cpus: os.sched_setaffinity(0, mine)
    r, blocked = Run(cell, client_cpus), 0
    try: blocked = r.go(res)
    except Stop as e: res["status"], res["why"] = r.abort[0] if r.abort else e.status, str(e)
    finally:
        r.close()
        if r.watch: res["watchdog"] = {**r.watch.summary(), "oldestRequestMs": r.oldest}
    res["swapMB"] += procstat.memory()["swapMB"]
    res["leaveAttempts"] = procstat.refused() - refused + blocked
    if res["leaveAttempts"]: res["status"] = "outside-host"
    if res["status"] == "ok" and (res["watchdog"]["maxMs"] or 0) > W["watchdog"]["slowMs"]: res["serverLimited"].append("probe")
    res["correct"] = res["status"] == "ok" and all(x["correct"] for x in res["correctness"].values())
    res["wallS"] = round(time.time() - began, 1)
    return res


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("cell", type=json.loads); p.add_argument("--harness-cpus", type=cpus); p.add_argument("--client-cpus", type=cpus)
    a = p.parse_args()
    if a.harness_cpus: os.sched_setaffinity(0, a.harness_cpus)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    print(json.dumps(run(a.cell, a.client_cpus)), flush=True)
