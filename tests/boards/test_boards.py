#!/usr/bin/env python3
"""test_boards.py - the files in boards/: rtlsim takes each, and each is a chip of its own.

    tests/boards/test_boards.py [--rtlsim build/rtlsim]

The chip's UUID and lot number make its MAC address, so two boards that share
both can't be on one network. The image is an endless loop: no firmware.
"""
import argparse, concurrent.futures, glob, json, os, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))

IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    files = sorted(glob.glob(os.path.join(HERE, "../../boards/*.json")))
    with tempfile.TemporaryDirectory(prefix="rtlsim-boards-") as d:
        image = os.path.join(d, "loop.bin")
        with open(image, "wb") as f:
            f.write(IMAGE)

        def refused(path):
            r = subprocess.run([a.rtlsim, "--image", image, "--board", path, "--cycles", "1000", "--quiet"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            return "" if r.returncode == 2 else f"{os.path.basename(path)}: {r.stderr.strip() or r.returncode}"

        with concurrent.futures.ThreadPoolExecutor(4) as ex:
            wrong = [w for w in ex.map(refused, files) if w]
    chips = {}
    for path in files:
        b = json.load(open(path))
        chips.setdefault((int(b["uuid"], 0), int(b["lot"], 0)), []).append(b["name"])
    shared = [names for names in chips.values() if len(names) > 1]
    ok = files and not wrong and not shared
    print(("PASS  " if ok else "FAIL  ") + f"boards/: rtlsim takes {len(files) - len(wrong)} of {len(files)} files, "
          f"{len(chips)} chips{'; ' + '; '.join(wrong[:5]) if wrong else ''}{'; the same chip: ' + str(shared) if shared else ''}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
