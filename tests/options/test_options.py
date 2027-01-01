#!/usr/bin/env python3
"""test_options.py - rtlsim's options: one that can't be right is refused, with the reason.

    tests/options/test_options.py [--rtlsim build/rtlsim]

Each of the BAD ends rtlsim with exit code 1 and a line that says what is
wrong, each of the GOOD runs. An image larger than the flash runs too, with
a line on what is left out: a full dump may be meant for a larger chip.
The image is an endless loop: no firmware.

The README's table has every option that rtlsim's usage line does.
"""
import argparse, os, re, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))

IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop
BAD = [("--flash-size 0", "power of two"), ("--link x=1g", "physical port"), ("--link =1g", "physical port"),
       ("--ageing 70000", "0-65535"), ("--ageing -1", "0-65535"), ("--ageing soon", "0-65535"),
       ("--early-reset-hang", "--switch-init"), ("--stale-flush 0", "from 1 on"), ("--stale-flush often", "from 1 on")]
GOOD = ["--flash-size 1M", "--link 4=1g", "--ageing 65535", "--early-reset-hang --switch-init 632c:1f0000", "--stale-flush 4"]
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()

    def run(image, options=""):
        r = subprocess.run([a.rtlsim, "--image", image, "--cycles", "1000", "--quiet", *options.split()],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        return r.returncode, r.stderr.strip()

    with tempfile.TemporaryDirectory(prefix="rtlsim-options-") as d:
        image, big = os.path.join(d, "loop.bin"), os.path.join(d, "big.bin")
        with open(image, "wb") as f:
            f.write(IMAGE)
        with open(big, "wb") as f:
            f.write(IMAGE + bytes(0x80000 - len(IMAGE) + 1))	# the default flash's 512 KiB, and a byte
        for o, why in BAD:
            rc, err = run(image, o)
            check(rc == 1 and why in err, f"{o}: exit {rc}, {err[:120] or 'nothing said'}")
        for o in GOOD:
            rc, err = run(image, o)
            check(rc == 2 and not err, f"{o}: runs{': ' + err[:120] if err else ''}")
        usage = set(re.findall(r"--[a-z][a-z0-9-]*", run(image, "--no-such-option")[1]))
        with open(os.path.join(HERE, "../../README.md")) as f:
            table = set(re.findall(r"--[a-z][a-z0-9-]*", "".join(l for l in f if l.startswith("|"))))
        check(len(usage) > 30 and usage <= table,
              f"README.md's table has all of rtlsim's {len(usage)} options{', but not ' + ' '.join(sorted(usage - table)) if usage - table else ''}")
        rc, err = run(big)
        check(rc == 2 and "524289 bytes" in err, f"an image a byte too large: runs, {err[:120] or 'nothing said'}")
    print("test_options: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
