#!/usr/bin/env python3
"""Adds two tones to every 60 ms of six seconds of synthetic speech, so that each piece can be found again in what the other end hears.
The speech is from oxidezap/whatsapp-bench (MIT, see speech-LICENSE.txt). usage: fixture.py <folder>"""
import hashlib, os, sys
import numpy as np

raw = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "speech.pcm"), "rb").read()
assert hashlib.sha256(raw).hexdigest() == "86c92d5c135627f2d7a9221c3d5e71b5fc2914f6ab90e71558c7166e7bf991f2"
speech = np.frombuffer(raw, dtype="<i2").reshape(100, 960); t = np.arange(960) / 16000
fade = np.minimum(1, np.minimum(np.arange(960), np.arange(959, -1, -1)) / 32); tone = lambda f: np.sin(2 * np.pi * t * f)
for side in range(2):
    frames = []
    for n in range(-36, 100):  # 36 pieces to warm up, then 100 with a number each
        k = (37 * n + 13) % 100
        tag = tone(400 + 100 * (k % 10)) + tone(1700 + 100 * (k // 10)) if n >= 0 else tone(650) + tone(1550)
        frames.append(np.clip(speech[n] * 0.52 + (tag * 3800 + tone(2850 + side * 300) * 2350) * fade, -32767, 32767))
    np.array(frames, dtype="<i2").tofile(f"{sys.argv[1]}/s6-{side}.pcm"); np.array(frames + frames[36:] * 4, dtype="<i2").tofile(f"{sys.argv[1]}/s30-{side}.pcm")
