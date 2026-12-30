#!/usr/bin/env python3
"""test_status.py - a copper port's PHY says how its link is, without a firmware.

    tests/phy/test_status.py [--rtlsim build/rtlsim]

The test reads the PHYs' status register as a firmware does:
- it has the link's speed, full duplex, and that there is a link;
- it follows the cable, and the PHY's power (test_port_off.py);
- the other ports' stay as they are, and a port of an SFP cage has none.
"""
import argparse, os, sys, tempfile
from test_port_off import BOARD, CAGE, CAGES_ON, HERE, OFF, ON, P, Q, power, reg_write
from rtlsim_ctl import Sim

DOWN = 0x0600			# RTLPlayground's "Down": not one of the speeds
UP = {"10m": 0x000c, "100m": 0x001c, "1g": 0x002c, "2g5": 0x021c}
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-phy-") as d:
        image = os.path.join(d, "phy.bin")
        with open(image, "wb") as f:
            f.write(b"\x00\x40" + b"\x00\x80\xfd")		# the header; nop, sjmp to the nop
        with Sim(image, board=BOARD, rtlsim=a.rtlsim, args=["--quiet"]) as sim:
            def write(writes):
                for s, v in writes:
                    sim.poke(f"s:{s:#x}", [v])

            def status():
                """0xa434 in MMD 31, of the ports P and Q and of the cage's"""
                got = []
                for p in (P, Q, CAGE):
                    write(((0xc2, 0xa4), (0xc3, 0x34), (0xc4, 31 << 3), (0xa5, p), (0xa0, 9)))
                    got.append(int.from_bytes(sim.peek("s:0xa6", 1) + sim.peek("s:0xa7", 1), "big"))
                return got

            def expect(want, msg):
                got = status()
                check(got == [want, DOWN, 0], f"{msg} ({', '.join(f'{v:#06x}' for v in got)})")
            write(reg_write(*CAGES_ON))
            sim.sfp(1, bytes(256))
            sim.link(CAGE, speed="10g")
            expect(DOWN, "no cable: no link")
            for speed, want in UP.items():
                sim.link(P, speed=speed)
                expect(want, f"port {P} linked at {speed}: its speed, full duplex, and the other ports' stay")
            write(power(OFF, P))
            expect(DOWN, "its PHY off: no link")
            write(power(ON, P))
            expect(UP["2g5"], "on again: as before")
            sim.link(P, False)
            expect(DOWN, "its cable pulled: no link")
    print("test_status: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
