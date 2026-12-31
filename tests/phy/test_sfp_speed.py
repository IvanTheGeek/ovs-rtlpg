#!/usr/bin/env python3
"""test_sfp_speed.py - an SFP cage's port links only at a speed that its SerDes and the cable's other end both have, without a firmware.

    tests/phy/test_sfp_speed.py [--rtlsim build/rtlsim]

A SerDes sends at one rate and listens for the same, by the mode that the
firmware gives it. The test writes the modes as a firmware does, with a module
and a cable in both cages:
- each of the 32 modes with each speed that the other end can have: a link or
  none, and its speed. An RTL8372 with a DAC between two of its cages had one
  with both at 1G, at 2.5G and at 10G, and with one at 1G and one at 10G neither
  end had any;
- a port that is set to another speed loses its link, and the firmware is told.
  No frame passes then, either way. It is back with the right mode, or once the
  other end has the mode's speed;
- an other end that nobody has described has the speed that the module is made
  for, by the rate in its EEPROM, and if that says none, any. A copper port's
  does up to 1G;
- a module for another speed in the place of the one that is in;
- with --nic the wire is dead while the speeds differ, with --ofp the port is
  down on the switch;
- --link PORT=up is a cable whose other end isn't described. A module that is
  made for another speed than --link has: rtlsim says that there is no link.
"""
import argparse, os, re, subprocess, sys, tempfile
import test_sfp_link
from test_port_off import BOARD, BROADCAST, HALT, HERE, P, SWITCH, code, port_mods, reg_write, wire, write_image
from test_sfp_link import MODES, OFF, ONE, TWO, Switch, check, modes

FX, GIG, TWO_AND_A_HALF, TEN = 0x05, 0x04, 0x16, 0x1a		# 100BASE-FX, 1000BASE-X, 2500BASE-X, 10GBASE-R
FITS = {"10m": (), "100m": (FX,), "1g": (0x02, GIG), "2g5": (0x12, TWO_AND_A_HALF), "5g": (), "10g": (0x0d, TEN)}	# the modes for a speed
CODES = {"100m": 1, "1g": 2, "2g5": 5, "10g": 4}		# what the link registers say then


def module(rate):
    """An EEPROM with that rate, in units of 100 MBd"""
    return bytes(12) + bytes((rate,)) + bytes(243)


def registers(rtlsim, image):
    with Switch(image, board=BOARD, rtlsim=rtlsim, args=["--quiet"]) as sim:
        for r in SWITCH.items():
            sim.write(*r)
        sim.nic_capture()
        sim.sfp(1, module(103))
        sim.sfp(2, module(103))
        for speed, fits in FITS.items():
            sim.link(ONE, speed=speed)
            sim.link(TWO, speed=speed)
            got = {}, {}
            for m in range(32):
                sim.write(MODES, modes(m, 31 - m))
                up = sim.links()[0]
                for port, mode, there in (ONE, m, got[0]), (TWO, 31 - m, got[1]):
                    if port in up:
                        there[mode] = up[port]
            want = dict.fromkeys(fits, CODES.get(speed))
            check(got == (want, want),
                  f"the other ends at {speed}: a link in the modes {[f'{m:#04x}' for m in fits]}, at that speed, and in no other {got}")

        sim.link(P)
        sim.link(ONE, speed="10g")
        sim.link(TWO, speed="1g")
        sim.write(MODES, modes(OFF, OFF))
        sim.links()
        got = []
        for m in ((TEN, GIG), (GIG, GIG), (TWO_AND_A_HALF, GIG), (TWO_AND_A_HALF, TEN), (TEN, TEN), (TEN, GIG)):
            sim.write(MODES, modes(*m))
            got.append((*sim.links(), sim.nic_inject(ONE, BROADCAST), sim.nic_inject(TWO, BROADCAST), sim.sends()))
        both, one, two = {P: 2, ONE: 4, TWO: 2}, {P: 2, ONE: 4}, {P: 2, TWO: 2}
        want = [(both, [TWO, ONE], True, True, [TWO, P, ONE]), (two, [ONE], False, True, [TWO, P]), (two, [], False, True, [TWO, P]),
                ({P: 2}, [TWO], False, False, [P]), (one, [ONE], True, False, [P, ONE]), (both, [TWO], True, True, [TWO, P, ONE])]
        check(got == want, f"10G and 1G at the other ends: each cage's port has its link, and frames pass there, in a mode for that alone, and the firmware is told {got}")
        check(sim.dark() == [], f"their pins say light all the time: the other ends send {sim.dark()}")

        got = []
        for speed in ("1g", "2g5", "10g", "10g"):
            sim.link(ONE, speed=speed)
            got.append(sim.links())
        check(got == [(two, [ONE]), (two, []), (both, [ONE]), (both, [])], f"the other end of cage 1's set to 1G, 2.5G and 10G, twice: a link at 10G alone {got}")

        got = {}
        sim.link(ONE)
        for rate in range(256):
            sim.sfp(1, module(rate))
            got[rate] = []
            for m in (FX, GIG, TWO_AND_A_HALF, TEN):
                sim.write(MODES, modes(m, GIG))
                if ONE in sim.links()[0]:
                    got[rate].append(m)
        want = {r: [FX] if r in (1, 2) else [GIG] if 10 <= r <= 13 else [TWO_AND_A_HALF] if 25 <= r <= 32 else [TEN] if r >= 98 else [FX, GIG, TWO_AND_A_HALF, TEN]
                for r in range(256)}
        wrong = {r: got[r] for r in got if got[r] != want[r]}
        check(not wrong, f"an other end that isn't described has the module's speed, by the rate in its EEPROM, 0 to 255, or any if that says none {wrong}")

        sim.sfp(1, module(103))		# the mode is 10G's
        sim.links()
        got = []
        for rate, speed in ((13, None), (103, None), (103, "10g"), (13, "10g")):
            if speed:
                sim.link(ONE, speed=speed)
                sim.links()
            sim.sfp(1, module(rate))
            got.append(sim.links())
        check(got == [(two, [ONE]), (both, [ONE]), (both, []), (both, [ONE])],
              f"one for 1G in the place of a 10G one: no link, and back with it. With 10G at the other end, by its speed, the link goes and is back {got}")

        got = []
        for speed in ("2g5", None, "100m", None):
            sim.link(P, speed=speed)
            got.append(sim.links()[0][P])
        check(got == [5, 2, 1, 2], f"a copper port, with 2.5G at the other end, not described, 100M, and not described: up to 1G then {got}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-phy-") as d:
        image, sock, ten, gig = (os.path.join(d, f) for f in ("phy.bin", "s", "ten.bin", "gig.bin"))
        for path, rate in (ten, 103), (gig, 13):
            with open(path, "wb") as f:
                f.write(module(rate))
        first = b"".join(code(reg_write(*r)) for r in SWITCH.items())
        at_ten, at_gig = (code(reg_write(MODES, modes(m, m))) for m in (TEN, GIG))
        write_image(image, first, at_ten, at_gig)
        registers(a.rtlsim, image)

        cage = "--sfp", f"1={ten}"
        got = [wire(a.rtlsim, image, sock, ONE, *args)[1] for args in ((*cage, "--link", f"{ONE}=10g"), cage, (*cage, "--link", f"{ONE}=1g"), ("--sfp", f"1={gig}"))]
        check(got == [[1, 3, 5], [1, 3, 5], [2, 4], [2, 4]],
              f"--nic on cage 1, frame 0 while it is off, 1 while it is at 10G, 2 at 1G, and so on: the CPU gets those that fit the other end, which has 10G, "
              f"what a module for 10G has, 1G, and what one for 1G has {got}")

        got = port_mods(a.rtlsim, image, sock, *cage, ports=(P, ONE, TWO, 0))
        check(got == [[(ONE, True), (TWO, True)], [(ONE, False)], [(ONE, True)], [(ONE, False)], [(ONE, True)]],
              f"--ofp, a module for 10G, the port at 10G, 1G, 10G and 1G: it is up on the switch while it is at 10G, and one that the board doesn't have stays {got}")
        got = port_mods(a.rtlsim, image, sock, *cage, "--link", f"{ONE}=1g", ports=(P, ONE, TWO))
        check(got == [[(ONE, True), (TWO, True)], [], [(ONE, False)], [(ONE, True)], [(ONE, False)]],
              f"... and with 1G at the other end, by --link, while it is at 1G {got}")

        def said(*args):
            """What rtlsim says of the cages at its start"""
            r = subprocess.run([a.rtlsim, "--image", image, "--cycles", "1000", "--quiet", *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, text=True)
            return re.findall(r"^rtlsim: port (\d) is SFP cage \d's, (which is empty|whose module is made for another speed)", r.stderr, re.M)
        got = [said(*cage, "--link", f"{ONE}={speed}") for speed in ("1g", "10g", "up", "down")] + [said(*cage)]
        check(got == [[(str(ONE), "whose module is made for another speed")], [], [], [], []],
              f"a module for 10G, and 1G, 10G, just a cable, none, or nothing by --link: rtlsim says of the first that there is no link {got}")
    print("test_sfp_speed: " + ("ALL PASS" if not test_sfp_link.failures else f"{test_sfp_link.failures} FAILED"))
    return 1 if test_sfp_link.failures else 0


if __name__ == "__main__":
    sys.exit(main())
