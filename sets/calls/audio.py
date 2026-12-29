"""Finds the numbered pieces in what each end heard. Runs after the client has ended."""
import json, os
import numpy as np

WARM = 36


def measure(folder, i):
    rx, tx = json.load(open(f"{folder}/out{i}.json")), json.load(open(f"{folder}/out{i ^ 1}.json"))["Tx"]
    x = np.fromfile(f"{folder}/out{i}.pcm", dtype="<i2").astype(float); events = np.array(rx["Rx"] or []).reshape(-1, 2)
    if events[:, 1].sum() != len(x): raise ValueError("recording and callbacks differ")
    count = len(tx) - WARM; out = {"offered": count, "submitted": sum(t >= 0 for t in tx[WARM:]), "verified": 0, "repeated": 0, "ordered": False, "wrongSide": False, "silent": True, "firstAudioMs": None, "delayMs": [], "lateFeed": 0}
    base = next((t - k * 60 for k, t in enumerate(tx) if t >= 0), 0); out["lateFeed"] = sum(t > base + k * 60 + 20 for k, t in enumerate(tx) if k >= WARM and t >= 0)
    if len(x) < 640: return out
    w = np.lib.stride_tricks.sliding_window_view(x, 640)[::80]; h = np.hanning(640); f = np.abs(np.fft.rfft(w * h, 1600, axis=1))[:, :320] * (2 / h.sum())

    def digit(start):
        band = f[:, start:start + 100:10]; order = np.argsort(band, axis=1); a, b = np.take_along_axis(band, order[:, -2:], axis=1).T; return order[:, -1], (b >= 600) & (b > 1.35 * a)

    lo, a = digit(40); hi, b = digit(170); ids = ((lo + 10 * hi - 13) * 73) % 100  # 73 undoes the 37 of fixture.py
    side = 285 + 30 * ((i ^ 1) % 2); other = 600 - side; directed = (f[:, side] > 200) & (f[:, side] > 2 * f[:, other])
    warm, valid, ends = (f[:, 65] > 700) & (f[:, 155] > 700) & directed, a & b & directed, events[:, 1].cumsum()
    at = lambda j: float(events[np.searchsorted(ends, j * 80 + 640), 0]); lasting = lambda c: np.flatnonzero(c[:-2] & c[1:-1] & c[2:]); found, repeated = {}, set()
    for j in lasting(valid):
        if not ids[j] == ids[j + 1] == ids[j + 2]: continue
        match = [k for k in range(int(ids[j]), count, 100) if tx[k + WARM] >= 0 and 0 <= at(j) - tx[k + WARM] < 2000]  # the numbers repeat after six seconds
        if len(match) != 1: continue
        k = match[0]
        if k in found and j - found[k] > 16: repeated.add(k)
        found.setdefault(k, j)
    first = lasting(warm)
    return out | {"verified": len(found), "repeated": len(repeated), "ordered": list(found) == sorted(found), "wrongSide": bool((f[:, other] > 500).sum() > max(10, directed.sum())), "silent": bool(np.sqrt(np.mean(x * x)) < 200),
                  "firstAudioMs": at(first[0]) - rx["Dial"] if len(first) else None, "delayMs": [round(at(j) - tx[k + WARM], 1) for k, j in found.items()]}


def check(folder, calls):
    """All directions together. Correct: every piece was handed over, at least 95 % came back in each direction, from the right side, in order and once."""
    d = [measure(folder, i) for i in range(2 * calls)]; delays = sorted(x for r in d for x in r["delayMs"]); firsts = [r["firstAudioMs"] for r in d if r["firstAudioMs"] is not None]
    good = [r["submitted"] == r["offered"] and r["verified"] >= 0.95 * r["offered"] and r["ordered"] and not (r["wrongSide"] or r["silent"] or r["repeated"]) for r in d]
    pick = lambda q: delays[min(len(delays) - 1, int(q * len(delays)))] if delays else None
    return {"correct": all(good), "directions": [{k: v for k, v in r.items() if k != "delayMs"} for r in d], "delayP50Ms": pick(0.5), "delayP99Ms": pick(0.99), "firstAudioMs": float(np.median(firsts)) if firsts else None,
            "missing": sum(r["offered"] - r["verified"] for r in d), "offered": sum(r["offered"] for r in d), "lateFeed": sum(r["lateFeed"] for r in d)}
