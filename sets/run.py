#!/usr/bin/env python3
"""One run of a set: harness/run.py as it is, and beside it what the database costs.
usage: run.py '{"lib": "zapo", "runtime": "node", "n": 50, "store": "postgres"}' [--harness-cpus 0 --client-cpus 1-2]"""
import argparse, glob, json, os, socket, statistics, struct, sys, threading, time

sys.path.insert(0, "/app/harness")
import run

DIR, GROUP = "/work/store", "/store-cgroup"  # the database's own disk, and the counters of the Postgres container


class Postgres:
    """Just enough of the protocol to ask for a few counters."""
    def __init__(self, port=5432):
        self.s = socket.create_connection(("127.0.0.1", port), 5); self.s.settimeout(30); self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1); self.f = self.s.makefile("rb")
        body = struct.pack("!i", 196608) + b"user\0postgres\0database\0postgres\0application_name\0harness\0\0"
        self.s.sendall(struct.pack("!i", len(body) + 4) + body); self._rows()

    def _rows(self):
        rows, bad = [], None
        while True:
            kind = self.f.read(1)
            if not kind: raise OSError("closed")
            data = self.f.read(struct.unpack("!i", self.f.read(4))[0] - 4)
            if kind == b"D":
                n, at, row = struct.unpack("!h", data[:2])[0], 2, []
                for _ in range(n):
                    size = struct.unpack("!i", data[at:at + 4])[0]; at += 4
                    row.append(None if size < 0 else data[at:at + size].decode()); at += max(size, 0)
                rows.append(row)
            if kind == b"E": bad = "refused"
            if kind == b"Z":
                if bad: raise OSError(bad)
                return rows

    def ask(self, text):
        body = text.encode() + b"\0"; self.s.sendall(b"Q" + struct.pack("!i", len(body) + 4) + body); return self._rows()


def lines(path):
    try: return {k: int(v) for k, v in (l.split() for l in open(path))}
    except (OSError, ValueError): return {}


def written(path):
    """Bytes a container gave to the disk, or None if the kernel does not count them for it."""
    try: return sum(int(x[7:]) for l in open(path) for x in l.split() if x.startswith("wbytes="))
    except OSError: return None


def sqlite_writes():
    """Transactions that changed something, over all files. SQLite counts them itself: in the header of the shared memory with a write-ahead log, else in the header of the file."""
    n = 0
    for f in glob.glob(f"{DIR}/*"):
        if f.endswith(("-wal", "-shm", "-journal")): continue
        try:
            head = open(f, "rb").read(100)
            if head[:15] != b"SQLite format 3": continue
            n += struct.unpack("=I", open(f + "-shm", "rb").read(12)[8:])[0] if head[18] == 2 else struct.unpack(">I", head[24:28])[0]
        except (OSError, struct.error, IndexError): pass
    return n


class Store:
    def __init__(self, kind):
        self.kind, self.pg, self.trip, self.peak = kind, None, None, 0
        if kind == "postgres":
            for _ in range(240):
                try: self.pg = Postgres(); break
                except OSError: time.sleep(0.5)
            if not self.pg: raise run.Stop("server-error", "no Postgres")
            self.pg.ask("CREATE EXTENSION IF NOT EXISTS pg_stat_statements"); took = []
            for _ in range(200): t = time.perf_counter(); self.pg.ask("SELECT 1"); took.append((time.perf_counter() - t) * 1000)
            self.trip = statistics.median(took)

    def read(self):
        try: return self.counters()
        except OSError as e: raise run.Stop("server-error", "Postgres gave no answer") from e

    def counters(self):
        o = {"clientWritten": written("/sys/fs/cgroup/io.stat")}
        if self.kind == "sqlite": o["writes"] = sqlite_writes()
        if self.pg:
            x, y = self.pg.ask("SELECT pg_snapshot_xmax(pg_current_snapshot()), pg_current_wal_insert_lsn() - '0/0', pg_database_size('postgres')")[0], self.pg.ask("SELECT coalesce(sum(calls) FILTER (WHERE query !~* '^(begin|commit|rollback)'), 0), coalesce(sum(calls), 0), count(*) FILTER (WHERE query ~* 'synchronous_commit') FROM pg_stat_statements WHERE query !~ 'pg_stat|pg_current|^SELECT \\$1$'")[0]
            c, connections = lines(f"{GROUP}/cpu.stat"), self.pg.ask("SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend' AND application_name <> 'harness'")[0][0]; opened = self.pg.ask("SELECT sessions FROM pg_stat_database WHERE datname = 'postgres'")[0][0]
            o |= {"writes": int(x[0]), "logBytes": int(float(x[1])), "sizeMB": int(x[2]) / 1048576, "statements": int(float(y[0])), "roundTrips": int(float(y[1])), "commitSettings": int(y[2]), "cpuMs": c.get("usage_usec", 0) / 1000 if c else None, "connections": int(connections), "opened": int(opened), "written": written(f"{GROUP}/io.stat"), "MB": self.memory()}
        elif self.kind: o["sizeMB"] = sum(os.path.getsize(f) for f in glob.glob(f"{DIR}/*") if os.path.exists(f)) / 1048576
        return o

    def memory(self):
        m = lines(f"{GROUP}/memory.stat"); return (m["anon"] + m["shmem"]) / 1048576 if "anon" in m else None


def disk():
    """Milliseconds until 4 kB are safe on this disk, median of 100."""
    took, f = [], os.open(f"{DIR}/.speed", os.O_CREAT | os.O_WRONLY, 0o600)
    for _ in range(100): t = time.perf_counter(); os.write(f, bytes(4096)); os.fdatasync(f); took.append((time.perf_counter() - t) * 1000)
    os.close(f); os.remove(f"{DIR}/.speed"); return statistics.median(took)


class Run(run.Run):
    last = None

    def __init__(self, cell, client_cpus):
        super().__init__(cell, client_cpus); Run.last, self.marks, self.store = self, [], None

    def go(self, res):
        res["fsyncMs"] = disk(); self.store = Store(self.cell.get("store")); return super().go(res)

    def sample(self):
        if self.store.pg: threading.Thread(target=self.watch_memory, daemon=True).start()
        super().sample()

    def watch_memory(self):
        while self.sampling: self.store.peak = max(self.store.peak, self.store.memory() or 0); time.sleep(0.25)

    def snap(self):
        """The database's counters are read outside the measured time: before the start and after the end."""
        first = len(self.marks) >= 3 and len(self.marks) % 2; mark = self.store.read() if first else None
        s = super().snap(); self.marks.append(mark or self.store.read()); return s


def store(r, res):
    """What the database did: until all were connected, and in each phase."""
    kind = r.store and r.store.kind; m = r.marks
    def between(a, b): return {k: b[k] - a[k] for k in ("writes", "statements", "roundTrips", "opened", "logBytes", "cpuMs", "written", "clientWritten") if a.get(k) is not None and b.get(k) is not None}
    out = {"kind": kind, "fsyncMs": res.get("fsyncMs"), "roundTripMs": r.store and r.store.trip}
    if len(m) > 1: out["connect"] = between(m[0], m[1])
    if len(m) > 2: out |= {"idleMB": m[2].get("MB"), "phases": {p["name"]: between(m[3 + 2 * k], m[4 + 2 * k]) for k, p in enumerate(run.W["phases"]) if len(m) > 4 + 2 * k}}
    if m: out |= {"sizeMB": m[-1].get("sizeMB"), "connections": max(x.get("connections") or 0 for x in m), "commitSettings": m[-1].get("commitSettings"), "peakMB": r.store.peak or None}
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("cell", type=json.loads); p.add_argument("--harness-cpus", type=run.cpus); p.add_argument("--client-cpus", type=run.cpus)
    a = p.parse_args()
    if a.harness_cpus: os.sched_setaffinity(0, a.harness_cpus)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"; run.Run = Run
    res = run.run(a.cell, a.client_cpus); res["store"] = store(Run.last, res)
    print(json.dumps(res), flush=True)
