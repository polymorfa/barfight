"""Writes the fixed media files and the text corpus. Same bytes on every machine."""
import hashlib, json, os, random, sys


def main(out):
    cfg = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "workload.json")))
    rng = random.Random(cfg["seed"])
    os.makedirs(out, exist_ok=True)
    index = {}
    for kind, name, count in (("I", "image", 4), ("V", "video", 2), ("F", "document", 1)):
        for i in range(count):
            data = rng.randbytes(cfg["mediaBytes"][name]) if hasattr(rng, "randbytes") else bytes(rng.getrandbits(8) for _ in range(cfg["mediaBytes"][name]))
            open(os.path.join(out, f"{kind}{i}.bin"), "wb").write(data)
            index[f"{kind}{i}"] = hashlib.sha256(data).hexdigest()
    words = "the a we you it order today please send price when ready thanks ok sure can will meeting address photo group call later tomorrow week yes no maybe question delivery payment great see there here time work home new plan team link code update check done almost".split()
    text = ""
    while len(text) < 4096:
        text += rng.choice(words) + rng.choice([" ", " ", " ", ", ", ". "])
    open(os.path.join(out, "corpus.txt"), "w").write(text[:4096])
    open(os.path.join(out, "thumb.bin"), "wb").write(b"\xff\xd8\xff\xe0" + bytes(rng.getrandbits(8) for _ in range(1400)))
    json.dump(index, open(os.path.join(out, "index.json"), "w"))


if __name__ == "__main__":
    main(sys.argv[1])
