#!/usr/bin/env python3
"""test_ageing.py - how long the chip keeps an address it has learned, without Open vSwitch and without a firmware.

    tests/chip/test_ageing.py [--rtlsim build/rtlsim]

The test is the firmware (registers through the SFRs, src/sys/switch_core.h), and
computers talk through nic inject. In --control time passes only as the test says,
so an address has to be there until its time is up and be gone a second later:

- 300 s after its last frame, or what --ageing says, and never with 0;
- each has a time of its own, which its next frame starts anew, also one at another port;
- only what was learned ages, or was written by the firmware as if it were: no
  static address, no multicast group;
- one that gets the place of another in the table doesn't get its age, nor does one that
  the firmware writes there.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from flows import BOARD, SWITCH, sfrs, write_image
from rtlsim_ctl import Sim

P, Q = 4, 5			# physical ports
IDLE = bytes.fromhex("438701 80fb")		# orl PCON,#1; sjmp to it: the CPU sleeps, and time passes fast
STATIC = 1 << 16
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Chip(Sim):
    def write(self, *regs):
        for r in regs:
            for s, v in sfrs(*r):
                self.poke(f"s:{s:#x}", [v])

    def talk(self, port, *hosts):
        for h in hosts:
            self.nic_inject(port, b"\xff" * 6 + bytes((2, 0, 0, 0, 0, h)) + b"\x88\xb5" + bytes(46))

    def entry(self, h, port, more=7 << 2, kind=1 << 29 | 1 << 16 | 0x0200, how=0, place=0):
        """A firmware's write of a host's entry: dynamic, unless there is more, or something else by its kind"""
        self.write((0x5cb0, how), (0x5cb8, h), (0x5cbc, (port & 3) << 30 | kind), (0x5cc0, more | port >> 2), (0x5cac, place << 16 | 4 << 8 | 3))

    def rows(self):
        return [[int(x, 16) for x in line.split()] for line in self.block("table dump l2")]

    def known(self):
        """{host: its port} in the table"""
        return {a & 0xff: b >> 30 | (c & 3) << 2 for _, a, b, c in self.rows()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-ageing-") as d:
        image = os.path.join(d, "idle.bin")
        write_image(image, {}, IDLE)

        def chip(*args):
            sim = Chip(image, board=BOARD, rtlsim=a.rtlsim, args=["--quiet", *args])
            sim.write(*SWITCH.items())
            sim.link(P)
            sim.link(Q)
            return sim

        with chip() as sim:
            sim.talk(P, 1)
            sim.run(299_990)
            got = [sim.known()]
            sim.run(1_020)
            check([*got, sim.known()] == [{1: P}, {}], f"an address is there for 300 s, and a second later it isn't {got + [sim.known()]}")

        with chip("--ageing", "3") as sim:
            sim.run(500)
            sim.talk(P, 1, 2, 3)
            sim.entry(0x11, P)
            sim.entry(0x12, P, STATIC)
            sim.entry(0x13, 0, 0, 1 << 28 | 0x010203)		# the group 224.1.2.3, with nobody in it
            sim.entry(0x14, 0, 0, 1 << 29 | 1 << 16 | 0x0100)	# a group by its MAC, 01:00:00:00:00:14
            sim.run(2_000)
            sim.talk(P, 2)		# 2 and 3 talk again, 3 at another port
            sim.talk(Q, 3)
            sim.entry(0x11, Q)		# the firmware writes its own again
            stay, late = {0x12: P, 0x13: 0, 0x14: 0}, {2: P, 3: Q, 0x11: Q}
            got = []
            for ms in 980, 1_020, 980, 1_020:			# at 3.48, 4.5, 5.48 and 6.5 s: 2.98 and 4 s after the first, and after the second frames
                sim.run(ms)
                got.append(sim.known())
            check(got[:2] == [{1: P, **late, **stay}, {**late, **stay}], f"--ageing 3: after 3 s one that was silent is gone, and two that talked and one that the firmware wrote anew are there {got[:2]}")
            check(got[2:] == [{**late, **stay}, stay], f"these go 3 s after that, also the one that had changed its port. What is static and the multicast groups stay {got[2:]}")
            sim.run(20_000)
            check(sim.known() == stay, f"these stay for ever {sim.known()}")

            sim.talk(P, 1)
            sim.run(2_900)
            sim.entry(1, P, how=1 << 18)		# deleted, 0.1 s before its time
            gone = sim.known()
            sim.talk(Q, 4)
            sim.run(2_900)
            got = sim.known()
            sim.run(1_100)
            check((gone, got, sim.known()) == (stay, {4: Q, **stay}, stay), f"one that comes just after another was deleted has its full time {gone, got, sim.known()}")

            sim.talk(P, 1)
            sim.run(2_900)
            sim.entry(5, Q, how=1 << 14, place=next(place for place, a, _, _ in sim.rows() if a == 1))		# a write by the place
            got = [sim.known()]
            for ms in 2_900, 1_100:
                sim.run(ms)
                got.append(sim.known())
            check(got == [{5: Q, **stay}] * 2 + [stay], f"and so has one that the firmware writes in the place of another {got}")

        with chip("--ageing", "0") as sim:
            sim.talk(P, 1)
            sim.run(20_000)
            check(sim.known() == {1: P}, f"--ageing 0: an address stays {sim.known()}")
    print("test_ageing: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
