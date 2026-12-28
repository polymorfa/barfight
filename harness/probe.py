"""The watchdog: a client of its own that keeps logging in while a run is going.
When it cannot log in, the test server stalled and the run says nothing about a library."""
import json, os, subprocess, threading

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "clients/node/probe.mjs")


def login(url, limit_ms):
    p = subprocess.run(["node", SCRIPT, url, "0", str(limit_ms)], capture_output=True, text=True, timeout=limit_ms / 1000 + 20)
    return json.loads(p.stdout or '{"ok": false}')


class Watch:
    def __init__(self, url, every_ms, limit_ms, on_failure):
        self.ms, self.failed, self.on_failure, self.stopped = [], 0, on_failure, False
        self.p = subprocess.Popen(["node", SCRIPT, url, str(every_ms), str(limit_ms)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for l in self.p.stdout:
            if self.stopped: return
            r = json.loads(l)
            if r["ok"]: self.ms.append(r["ms"])
            else: self.failed += 1; self.on_failure()

    def stop(self):
        self.stopped = True
        if self.p.poll() is None: self.p.kill()

    def summary(self):
        return {"logins": len(self.ms) + self.failed, "failed": self.failed, "maxMs": max(self.ms, default=None)}
