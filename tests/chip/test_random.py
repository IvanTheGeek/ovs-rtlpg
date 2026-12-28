#!/usr/bin/env python3
"""test_random.py - the chip's random number (src/sys/switch_core.cpp), without a firmware.

    tests/chip/test_random.py [--rtlsim build/rtlsim]

The test is the firmware: it reads and writes the switch core's registers
through the SFRs (src/sys/switch_core.h), and the image only idles. The number
has 48 bits, 32 at 0x107c and 16 at 0x1080. As on an RTL8372:

- every read gives the same one, also later, until bit 3 of 0x106c asks for a
  new one, which is there at once;
- that bit is clear again then. The others have loop detection's settings, and
  a write to them alone asks for nothing.

And a run gets the same numbers as the one before, so that a test can count on
them.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

SETTINGS, ASK, LOW, HIGH = 0x106c, 8, 0x107c, 0x1080
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Chip(Sim):
    def sfr(self, *writes):
        for s, v in writes:
            self.poke(f"s:{s:#x}", [v])

    def write(self, addr, val):
        self.sfr(*zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))

    def read(self, addr):
        self.sfr(*zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
        return int.from_bytes(b"".join(self.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

    def number(self):
        return self.read(HIGH) << 32 | self.read(LOW)

    def ask(self):
        self.write(SETTINGS, self.read(SETTINGS) | ASK)
        return self.number()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-random-") as d:
        image = os.path.join(d, "loop.bin")
        with open(image, "wb") as f:
            f.write(b"\x00\x40" + b"\x00\x80\xfd")		# the header; nop, sjmp to the nop
        with Chip(image, rtlsim=a.rtlsim, args=["--quiet"]) as c:
            before = c.read(SETTINGS)
            first = c.ask()
            again = [c.number() for _ in range(5)]
            c.run(500)
            again.append(c.number())
            check(first and set(again) == {first}, f"asked for once: {first:012x}, and so it stays, 5 reads long and half a second later")
            check(c.read(SETTINGS) == before, f"the bit that asked is clear again, and the others are as before: {before:x}, {c.read(SETTINGS):x}")
            c.write(SETTINGS, 0x25)
            check((c.read(SETTINGS), c.number()) == (0x25, first), "loop detection's settings are written: the number stays")
            second = c.ask()
            check(second != first and c.read(SETTINGS) == 0x25, f"asked for again: a new one, {second:012x}, and the settings stay")
            c.write(SETTINGS, before)
            many = [c.ask() for _ in range(200)]
            check(len({first, second, *many}) == 202, "200 more: all different")
            ones = [sum(n >> b & 1 for n in many) for b in range(64)]
            check(all(60 < n < 140 for n in ones[:48]) and not any(ones[48:]), f"each of 48 bits is set in some half of them, {min(ones[:48])} to {max(ones[:48])}, and none above")
            pairs = [(i, j) for i in range(48) for j in range(i) if len({(n >> i ^ n >> j) & 1 for n in many}) == 1]
            check(not pairs, f"... and none is always as another one {pairs[:5] or ''}")
        with Chip(image, rtlsim=a.rtlsim, args=["--quiet"]) as c:
            check([c.ask(), c.ask()] == [first, second], "another run gets the same ones")
    print("test_random: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
