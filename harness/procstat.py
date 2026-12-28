"""Counters of a process and of the machine, read from /proc."""
import os, time

TICK = 1000 / os.sysconf("SC_CLK_TCK")


def usage(pid):
    """CPU time in ms and memory in MB. `privateMB` is memory only this process has (anonymous, shared and swapped pages);
    `rssMB` also counts file pages such as the program itself."""
    try:
        stat = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
        kb = {k: int(v.split()[0]) for k, v in (l.split(":", 1) for l in open(f"/proc/{pid}/status")) if k in ("VmRSS", "RssAnon", "RssShmem", "VmSwap", "VmHWM", "Threads")}
    except (OSError, IndexError): return None
    if "VmRSS" not in kb: return None
    return {"cpuMs": (int(stat[11]) + int(stat[12])) * TICK, "rssMB": kb["VmRSS"] / 1024, "maxRssMB": kb["VmHWM"] / 1024,
            "privateMB": (kb["RssAnon"] + kb["RssShmem"] + kb.get("VmSwap", 0)) / 1024, "threads": kb["Threads"]}


def machine():
    """Seconds of all cores since start: work in processes, interrupts, and time the host gave to others (steal)."""
    v = [int(x) * TICK / 1000 for x in open("/proc/stat").readline().split()[1:9]]
    return {"busy": v[0] + v[1] + v[2], "irq": v[5] + v[6], "steal": v[7]}


def memory():
    m = {l.split(":")[0]: int(l.split()[1]) for l in open("/proc/meminfo")}
    return {"totalMB": m["MemTotal"] / 1024, "freePct": 100 * m["MemAvailable"] / m["MemTotal"], "swapMB": (m["SwapTotal"] - m["SwapFree"]) / 1024}


def refused():
    """Packets and connects the kernel refused because this network has no way out."""
    n = 0
    lines = open("/proc/net/snmp").read().split("\n")
    for head, row in zip(lines, lines[1:]):
        if head.startswith("Ip:") and "OutNoRoutes" in head: n += int(row.split()[head.split().index("OutNoRoutes")])
    if os.path.exists("/proc/net/snmp6"):
        n += sum(int(l.split()[1]) for l in open("/proc/net/snmp6") if l.startswith("Ip6OutNoRoutes"))
    return n


def calibrate():
    """Milliseconds for a fixed piece of single-core work, median of 7. Tells how fast this core is right now."""
    took = []
    for _ in range(7):
        t, x = time.perf_counter(), 1
        for i in range(400000): x = (x * 31 + i) & 0xFFFFFFFF
        took.append((time.perf_counter() - t) * 1000)
    return round(sorted(took)[3], 2)
