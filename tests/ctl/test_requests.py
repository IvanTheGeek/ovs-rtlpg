#!/usr/bin/env python3
"""test_requests.py - rtlsim --control: a client's mistake doesn't end the simulator.

    tests/ctl/test_requests.py [--rtlsim build/rtlsim]

- A number that is none, or too large, is an "err" reply, and the next
  request is answered.
- A client that goes away without reading its replies ends rtlsim as quit
  does, with exit code 0, not with SIGPIPE.

The image is an endless loop: no firmware.
"""
import argparse, os, socket, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop
BAD = "stat set 1 1 zz", "run 99999999999999999999", "sfp zz empty", "nic inject zz 00"
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def answer(sim, line):
    try:
        return "ok " + sim.cmd(line)
    except Exception as e:		# an err reply, or none: rtlsim went away
        return str(e)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-ctl-") as d:
        image, path = os.path.join(d, "loop.bin"), os.path.join(d, "ctl.sock")
        with open(image, "wb") as f:
            f.write(IMAGE)
        for line in BAD:
            sim = Sim(image, rtlsim=a.rtlsim, args=["--quiet"], stderr=subprocess.DEVNULL)
            got, then = answer(sim, line), answer(sim, "time")
            sim.close()
            check(not got.startswith("ok") and then.startswith("ok") and sim.p.returncode == 0,
                  f"{line}: {got or 'no reply'}; then time: {then or 'no reply'}; exit {sim.p.returncode}")

        p = subprocess.Popen([a.rtlsim, "--control", path, "--image", image, "--quiet"], stdin=subprocess.DEVNULL)
        while not os.path.exists(path) and p.poll() is None:
            time.sleep(0.01)
        s = socket.socket(socket.AF_UNIX)
        s.connect(path)
        s.sendall(b"time\n" * 1000)
        s.close()
        check(p.wait(30) == 0, f"a client that asks 1,000 times and goes away: exit {p.returncode}")
    print("test_requests: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
