#!/usr/bin/env python3
"""One run of the voice calls: one library, both ends of all calls in one process, against the test server on this machine.
Runs inside the client container and prints one JSON object as its last line. It uses the login, the counters and the watchdog of harness/ as they are.
usage: run.py '{"lib": "zapo", "runtime": "node", "calls": 1, "seconds": 6}' [--harness-cpus 0 --client-cpus 1-3]"""
import argparse, json, os, subprocess, sys, threading, time

sys.path.insert(0, "/app/harness")
import probe, procstat, run
import audio

APP, DIR, W = "/app/calls", "/work", run.W
NATIVE = ("whatsmeow", "hypermeow", "whatsapp-rust")


class Calls(run.Run):
    def client_process(self):
        c, info = self.cell, self.info
        cfg = {"url": info["chat"], "control": run.CONTROL, "host": info["chat"].split("/")[2], "key": info["key"], "mediaPort": info["media"], "caPem": f"{DIR}/ca.pem", "opts": [], "calls": c["calls"], "audio": f"{APP}/audio/s{c['seconds']}-", "out": DIR}
        env = {"PATH": os.environ["PATH"], "HOME": DIR, "BENCH_MEDIA_PORT": str(info["media"]), "NODE_EXTRA_CA_CERTS": cfg["caPem"]}
        if c["lib"] in NATIVE: argv = [f"{APP}/bin/{c['lib']}"]
        else:
            if not info.get("callCertificate"): raise run.Stop("server-error", "no calls in this test server")
            env["BENCH_CALL_CERT"] = info["callCertificate"].split(" ")[-1]; cfg["kind"] = c["lib"].split("-")[0]
            cfg["path"] = f"{APP}/node/" + ("zapo-calls" if cfg["kind"] == "zapo" else "baileys/node_modules/baileys"); argv = [c.get("runtime", "node"), "-r", "/app/clients/node/guard.cjs", f"{APP}/node/calls.mjs"]
        json.dump(cfg, open(f"{DIR}/client.json", "w")); return argv + [f"{DIR}/client.json"], env

    def go(self, res):
        c = self.cell; self.wait_for_server(); self.info = run.server("info"); open(f"{DIR}/ca.pem", "w").write(self.info["ca"])
        w = W["watchdog"]; self.watch = probe.Watch(self.info["chat"], w["everyMs"], w["limitMs"], lambda: self.stop("server-stalled", "the probe could not log in"))
        argv, env = self.client_process(); self.client = Process(argv, env, self.client_cpus)
        for f in (self.health, self.sample): threading.Thread(target=f, daemon=True).start()
        marks = {}
        for ev, limit in (("started", 60), ("paired", 60 + 30 * c["calls"]), ("dial", 10), ("answered", 45), ("begin", 10), ("end", c["seconds"] + 10)):
            self.client.wait(ev, limit, self); marks[ev] = self.snap()
            if ev == "paired": run.server("usage", reset=True)
            if ev == "begin": run.server("usage", reset=True)
            if ev == "end": load = run.server("usage", reset=True)
        f = self.client.wait("finished", 30, self); self.sampling = False
        a, b = marks["begin"], marks["end"]; wall = b["t"] - a["t"]; d = lambda part, key: b[part][key] - a[part][key]; mem = lambda x, y: [s[1] for s in self.samples if x["t"] <= s[0] <= y["t"]]
        cpu, srv, own = d("client", "cpuMs"), d("server", "cpuMs"), b["ownMs"] - a["ownMs"]; idle = sorted(mem(marks["paired"], marks["dial"])); lim = W["serverLimits"]
        res |= {"runtime": f["runtime"], "errors": [{"text": p["k"][:200], "n": p["n"]} for p in f["problems"][:40]], "wallMs": wall, "cpuMsPerCallSecond": cpu / c["calls"] / (wall / 1000), "clientCores": cpu / wall, "serverCores": srv / wall, "harnessCores": own / wall,
                "stealCores": d("machine", "steal") * 1000 / wall, "irqCores": d("machine", "irq") * 1000 / wall, "otherCores": max(0, (d("machine", "busy") * 1000 - cpu - srv - own) / wall), "idleMB": idle[len(idle) // 2] if idle else None, "peakMB": max(mem(marks["dial"], b), default=None),
                "setupMs": marks["answered"]["t"] - marks["dial"]["t"], "setupCpuMs": marks["answered"]["client"]["cpuMs"] - marks["dial"]["client"]["cpuMs"], "serverLimited": load["timerLateP99Ms"] > lim["timerLateP99Ms"] or srv / wall > lim["coresShare"]}
        try: self.client.p.wait(15)
        except subprocess.TimeoutExpired: self.client.p.kill()
        res["audio"] = audio.check(DIR, c["calls"]); return f["blocked"]


class Process(run.Client):
    """The client process, read and awaited like the message client."""
    def __init__(self, argv, env, cpus):
        self.events, self.cond, self.count, self.beats = [], threading.Condition(), {}, 0; self.err = open(f"{DIR}/client.err", "w+")
        self.p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self.err, text=True, env=env, cwd=DIR, preexec_fn=(lambda: os.sched_setaffinity(0, cpus)) if cpus else None)
        self.pid = self.p.pid; threading.Thread(target=self._read, daemon=True).start()


def one(cell, client_cpus):
    began, refused = time.time(), procstat.refused(); res = {"cell": cell, "status": "ok"}; mine = os.sched_getaffinity(0)
    if client_cpus: os.sched_setaffinity(0, client_cpus)
    res["calibrationMs"] = procstat.calibrate(); os.sched_setaffinity(0, mine); r, blocked = Calls(cell, client_cpus), 0
    try: blocked = r.go(res)
    except run.Stop as e: res["status"], res["why"] = r.abort[0] if r.abort else e.status, str(e)
    except (OSError, ValueError, KeyError) as e: res["status"], res["why"] = "harness-error", f"{type(e).__name__}: {e}"
    finally:
        r.close()
        if r.watch: res["watchdog"] = r.watch.summary()
    res["refused"] = procstat.refused() - refused + blocked  # attempts to reach something outside this machine
    if res["status"] == "ok" and blocked: res["status"] = "outside-host"
    res["correct"] = res["status"] == "ok" and res["audio"]["correct"]; res["wallS"] = round(time.time() - began, 1); return res


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("cell", type=json.loads); p.add_argument("--harness-cpus", type=run.cpus); p.add_argument("--client-cpus", type=run.cpus); a = p.parse_args()
    if a.harness_cpus: os.sched_setaffinity(0, a.harness_cpus)
    os.environ["OPENBLAS_NUM_THREADS"] = "1"; print(json.dumps(one(a.cell, a.client_cpus)), flush=True)
