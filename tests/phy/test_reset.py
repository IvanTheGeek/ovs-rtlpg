#!/usr/bin/env python3
"""test_reset.py - what a chip reset does to the copper ports, without a firmware.

    tests/phy/test_reset.py [--rtlsim build/rtlsim]

The test sets a port's PHY as RTLPlayground's port N speed and port N off do,
resets the chip, and switches all the PHYs off and on, as that firmware does at
its start. Then, for a PHY in the switch chip itself:
- its settings are gone with the reset, and it offers all it has. The port
  keeps the link that it had until the PHY is switched off, and is then back at
  the best that both ends have;
- one that was switched off is on again, and one that didn't negotiate does;
- the firmware isn't told of a link that the reset itself has brought;
- with --ofp, the switch is asked to take up a port that was off.
A PHY in another chip, as an RTL8373's ports 0 to 3 have it, is as before the
reset: set to one speed, or off.
"""
import argparse, os, sys, tempfile
from test_negotiation import AN, CONTROL, POWER, Bench, phy, port_speed
from test_port_off import BOARD, HERE, OFF, ON, P, Q, code, port_mods, power, reg_write, write_image
from rtlsim_ctl import Sim

RTL8373 = os.path.join(HERE, "../../boards/default_8c_1sfp.json")		# with an RTL8224 for its ports 0 to 3
REGISTERS = AN, (7, 0x10), (7, 0x20), (31, 0xa412), CONTROL, POWER, (30, 0x141)
START = [0x3000, 0x15e1, 0x6081, 0x0200, 0x1140, 0, 0]		# what they are at power-on
RESET = 0x24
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
        write_image(image, b"")
        for board, port, own in ((BOARD, P, True), (RTL8373, 7, True), (RTL8373, 0, False), (RTL8373, 3, False)):
            where = f"port {port}, " + ("a PHY in the chip itself" if own else "a PHY in another chip")
            to_100m = port_speed(port, "100f") + phy(port, (30, 0x141), 0x80aa)
            kept = [0x3000, 0x1501, 0x6001, 0, 0x1140, 0, 0x80aa]
            stays = phy(port, CONTROL, 0x0140) + port_speed(port, "100f")		# it doesn't negotiate, so the link stays at 2.5G
            for what, writes, before, own_has, other_has, other_keeps in (
                    ("set to 100M", to_100m, "100f", ("100f", "2500f"), ("100f", "100f"), kept),
                    ("switched off", power(OFF, port), None, ("2500f", "2500f"), (None, "2500f"), START[:5] + [OFF, 0]),
                    ("not negotiating", stays, "2500f", ("2500f", "2500f"), None, None)):		# another chip's then: not modelled
                if not (own or other_has):
                    continue
                with Sim(image, board=board, rtlsim=a.rtlsim, args=["--quiet"]) as sim:		# the image isn't told to run
                    b = Bench(sim, port)
                    sim.link(port, speed="2g5")
                    b.write(writes)
                    was = b.link()
                    sim.reset()
                    got, regs, told = [b.link()], [b.phy(r) for r in REGISTERS], b.told()
                    b.write(power(OFF, *range(8)))
                    got.append(b.link())
                    b.write(power(ON, *range(8)))
                    got.append(b.link())
                at_reset, started = own_has if own else other_has
                check((was, got) == (before, [at_reset, None, started]), f"{where}, {what}: its link then, after the reset, off and on again {[was, *got]}")
                check(regs == (START if own else other_keeps) and not told, "... its registers after the reset, and is the firmware told of a link? "
                      + " ".join(f"{r:#06x}" for r in regs) + f", {told}")

        write_image(image, b"", code(power(OFF, P)), code(reg_write(RESET, 1)))		# after the reset it waits for a character as before
        got = port_mods(a.rtlsim, image, os.path.join(d, "s"))
        check(got == [[], [(P, True)], [(P, False)]] + [[(P, True)], [(P, False)]],
              f"--ofp, the port switched off, then a chip reset, twice: the switch is asked to take it down and up {got}")
    print("test_reset: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
