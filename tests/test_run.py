"""One whole run with a fake client process and a fake test server: no container, no library, a few seconds."""
import base64, copy, gzip, json, os, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, f"{ROOT}/harness"]
import analyze, bench, run

CLIENT = '''#!%s
import json, sys, threading, time
cfg = json.load(open(sys.argv[1])); log = open(cfg["log"], "w", buffering=1); notes = open(cfg["log"] + ".server", "a", buffering=1); lock = threading.Lock()
def say(**o):
    with lock: print(json.dumps(o), flush=True)
stanza = lambda i: "3EB0%%018X" %% i
now = lambda: time.time() * 1000
state = {}
def replay(path, t0, phase):
    for n, l in enumerate(open(path).read().splitlines()):
        i, at, kind, sender, chat, ref, *_ = l.split("\\t"); time.sleep(max(0, (t0 + float(at) - now()) / 1000)); i = int(i)
        if kind == "T": continue
        log.write(f"S {i} {now():.2f} {now():.2f}\\n")
        if kind in "AX": log.write(f"K {i} {now():.2f} 1 ok\\n"); continue
        if phase == "main" and cfg["lib"] == "hypermeow" and kind == "D" and not state.get("failed"): state["failed"] = 1; log.write(f"K {i} {now():.2f} 1 fail write /tmp/x: no space left on device\\n"); continue
        notes.write(f"I {stanza(i)} p{sender} {now():.3f}\\n"); log.write(f"K {i} {now():.2f} 1 ok\\n")
        k = int(chat[1:]); to = [k] if chat[0] == "d" else [m for m in state["plan"]["groups"][k]["members"] if m != int(sender)]
        for r in to:
            notes.write(f"O {stanza(i)} p{r} {now():.3f}\\n")
            log.write(f"R {r} {i} {now():.2f} 1 {ref if kind in 'RQE' else 0} {'T' if kind in 'DG' else kind}\\n")
            if kind in "IVF": log.write(f"M {r} {i} {now():.2f} 1 9 1\\n")
say(ev="started")
say(ev="ready", wallMs=5, p50Ms=1, accounts=[f"p{i}:1@x" for i in range(cfg["count"])])
def beat():
    while True: time.sleep(0.05); say(ev="count")
threading.Thread(target=beat, daemon=True).start()
for l in sys.stdin:
    q = json.loads(l); op = q["op"]
    if op == "plan": state["plan"] = {"groups": [json.loads(g) for g in q["groups"]]}; say(ev="planned")
    if op in ("gc", "mark"): say(ev=op)
    if op == "go": threading.Thread(target=replay, args=(cfg["prime"] if q["phase"] == "prime" else cfg["main"], q["t0"], q["phase"]), daemon=True).start()
    if op == "finish": say(ev="finished", runtime="fake", problems=[{"k": "error | send failed | /tmp/secret", "n": 1}], network={}); break
''' % sys.executable


class WholeRun(unittest.TestCase):
    def go(self, lib):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup); d = d.name; os.makedirs(f"{d}/bin"); open(f"{d}/bin/{lib}", "w").write(CLIENT); os.chmod(f"{d}/bin/{lib}", 0o755)
        class Control(BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            def do_POST(self):
                q = json.loads(self.rfile.read(int(self.headers["content-length"])))
                usage = {"cpuMs": 0, "memoryMB": 1, "oldestRequestMs": 0, "timerLateP99Ms": 0, "requestP99Ms": 0, "retries": 0}
                out = {"info": lambda: {"chat": "ws://x/ws", "media": 1, "ca": "", "key": ""}, "addresses": lambda: {"addresses": q["accounts"]}, "groups": lambda: {"groups": [json.dumps({"n": n, "members": [int(m[1:]) for m in g["members"]]}) for n, g in enumerate(q["groups"])]},
                       "extra": lambda: {"accounts": ["e"] * q["count"]}, "usage": lambda: usage, "records": lambda: {"records": open(f"{d}/client.log.server").read()}}[q["op"]]()
                raw = json.dumps(out).encode(); self.send_response(200); self.send_header("content-length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
        http = HTTPServer(("127.0.0.1", 0), Control); threading.Thread(target=http.serve_forever, daemon=True).start(); self.addCleanup(http.server_close); self.addCleanup(http.shutdown)
        class Watch:
            def __init__(self, *a): self.p = type("P", (), {"pid": os.getpid()})
            def stop(self): pass
        old = {k: getattr(run, k) for k in ("APP", "CONTROL", "W")}; stat = {k: getattr(run.procstat, k) for k in ("usage", "machine", "memory")}; watch = run.probe.Watch
        def back(): [setattr(run, k, v) for k, v in old.items()]; [setattr(run.procstat, k, v) for k, v in stat.items()]; run.probe.Watch = watch
        self.addCleanup(back)
        w = copy.deepcopy(run.W); w["settleSeconds"] = 0; w["overload"]["stallBeats"] = 20
        for p in w["phases"]: p.update(warmS=0.2, windowS={"50": 1.5})
        run.APP, run.CONTROL, run.W, run.probe.Watch = d, f"http://127.0.0.1:{http.server_port}/control", w, Watch
        run.procstat.usage = lambda pid: {"cpuMs": 1, "rssMB": 1, "privateMB": 1}; run.procstat.machine = lambda: {"busy": 0, "irq": 0, "steal": 0}; run.procstat.memory = lambda: {"freePct": 90, "swapMB": 0}
        r = run.Run({"lib": lib, "n": 24, "records": True}, None); r.dir = d; r.wait_for_server = lambda: None; res = {"status": "ok"}
        try: r.go(res)
        finally: r.close(); r.client.p.wait(); r.client.err.close(); r.client.p.stdin.close()
        res["correct"] = all(c["correct"] for c in res["correctness"].values()); return res

    def test_everything_fits_together(self):
        """One direct message fails on purpose, everything else arrives."""
        res = self.go("hypermeow"); c = bench.clean(res)
        self.assertEqual(list(c["phases"]), list(bench.PHASES)); self.assertEqual(bench.overloaded(c), []); self.assertFalse(res["correct"])
        for name, p in c["phases"].items():
            self.assertTrue(analyze.adds_up({**p["counts"], "failedWhy": p["failedWhy"]})); self.assertEqual(p["counts"]["planned"], p["counts"]["started"]); self.assertEqual(p["failedWhy"], {"no-space": 1} if name == "mixed" else {})
        self.assertEqual([bench.total(c, k) for k in ("failed", "notSent", *(k for k in bench.FAULTS if k != "failed"))], [1, 1] + [0] * (len(bench.FAULTS) - 1))
        self.assertNotIn("/tmp", json.dumps(c) + json.dumps(res["errors"]))
        rows = [r.split("\t") for r in gzip.decompress(base64.b64decode(res["records"])).decode().split("\n")]
        self.assertEqual(len(rows), bench.total(c, "expected")); self.assertTrue(all(len(r) == 13 for r in rows)); self.assertEqual([r[8] for r in rows if not all(r)], ["!no-space"])


if __name__ == "__main__": unittest.main()
