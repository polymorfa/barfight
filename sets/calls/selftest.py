"""The search for the numbered pieces, on audio that needs no call. Runs while the image is built. usage: selftest.py <folder of fixture.py>"""
import json, sys, tempfile
import numpy as np
import audio


def hear(side=1, packet=320, delay=80, long=False, change=None):
    with tempfile.TemporaryDirectory() as d:
        x = np.fromfile(f"{sys.argv[1]}/s{30 if long else 6}-{side}.pcm", dtype="<i2").reshape(-1, 960)
        if change: change(x[audio.WARM:])
        x.tofile(f"{d}/out0.pcm"); json.dump({"Dial": 0, "Rx": [[delay + k * packet / 16, packet] for k in range(x.size // packet)]}, open(f"{d}/out0.json", "w"))
        json.dump({"Tx": [60 * k for k in range(len(x))]}, open(f"{d}/out1.json", "w")); return audio.measure(d, 0)


def broken(x): x[41] = 0; x[82] = x[81]


for packet in (320, 960):
    m, late = hear(packet=packet), hear(packet=packet, delay=380)
    assert m["verified"] == 100 and m["ordered"] and m["firstAudioMs"] is not None and np.median(late["delayMs"]) - np.median(m["delayMs"]) == 300
assert hear(long=True)["verified"] == 500
assert hear(side=0)["wrongSide"] and hear(side=0)["verified"] == 0
def silence(x): x.base.fill(0) if x.base is not None else x.fill(0)
m = hear(change=silence); assert m["silent"] and m["verified"] == 0
m = hear(change=broken); assert (m["verified"], m["repeated"]) == (98, 1), m
print("audio check: ok")
