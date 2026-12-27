"""chip.py - the switch core for tests without a firmware: the test is the firmware.

Chip() is rtlsim --control with an endless loop for its image. write() and
read() go to a switch register through the SFRs that a firmware uses for it
(src/sys/switch_core.h). results() runs a test's functions and reports.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

BOARD = os.path.join(HERE, "../../boards/swgt024_v2_0_unmanaged.json")	# 3-8 the ports, 9 the CPU's
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Chip(Sim):
    def __init__(self, rtlsim, args=()):
        self.files = tempfile.TemporaryDirectory(prefix="rtlsim-chip-")
        image = self.file("loop.bin")
        with open(image, "wb") as f:
            f.write(b"\x00\x40" + b"\x00\x80\xfd")		# the header; nop, sjmp to the nop
        super().__init__(image, board=BOARD, rtlsim=rtlsim, args=["--quiet", *args])

    def file(self, name):
        return os.path.join(self.files.name, name)

    def close(self):
        super().close()
        self.files.cleanup()

    def sfr(self, *writes):
        for s, v in writes:
            self.poke(f"s:{s:#x}", [v])

    def write(self, addr, val):
        self.sfr(*zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))

    def read(self, addr):
        self.sfr(*zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
        return int.from_bytes(b"".join(self.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")


def results(name, *tests):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    for t in tests:
        t(a.rtlsim)
    print(f"{name}: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0
