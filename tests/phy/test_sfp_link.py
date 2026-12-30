#!/usr/bin/env python3
"""test_sfp_link.py - an SFP cage's port has a link only with a module in it and its SerDes on, without a firmware.

    tests/phy/test_sfp_link.py [--rtlsim build/rtlsim]

The test writes the SerDes's modes as a firmware does:
- out of reset both are off, so a cage with a module and a cable has no link:
  no frame comes in, and the CPU's don't go out;
- in any other mode it has one, at the speed of the cable's other end, and the
  firmware is told of it, and of its end. Each cage goes by its own five bits;
- from one mode to another the link goes and is back;
- an empty cage has none in any mode. It goes with the module that is pulled,
  and comes with one that is put in;
- a chip reset switches both off, and the firmware hears nothing of it. The
  links are back once it has set the cages up again;
- the cage's LOS pin goes by the light from the other end, not by the SerDes;
- a copper port doesn't go by them, not even one with a PHY beside the chip;
- with --nic the wire is dead without a link, and has --link's speed with one;
- with --ofp the port is down on the switch, for what is on it to have no link
  either, until the firmware has set the cage up, and always if that is empty.
  When rtlsim ends all are as they were before;
- a cable in an empty cage: rtlsim says that it has no link.
"""
import argparse, json, os, re, subprocess, sys, tempfile
from test_port_off import BOARD, BROADCAST, CHANGED, HALT, HERE, P, PATIENCE, SWITCH, UP, Ovs, code, firmware, port_mods, reg_write, wire, write_image
from rtlsim_ctl import Sim

PHYS = os.path.join(HERE, "../../boards/hasivo_s600w_4gt_2xgt_se.json")		# with a PHY where BOARD has a cage
ONE, TWO = 8, 3				# physical: the ports of cages 1 and 2
LOS = {ONE: 1 << 37 - 32, TWO: 1 << 51 - 32}	# their pins, in GPIO_INPUT_1
MODES, OFF, RESET = 0x7b20, 0x1f, 0x24
LOOP = b"\x00\x80\xfd"			# nop, sjmp to it: until the chip reset comes
TEN, TWO_AND_A_HALF, GIG = 0x1a, 0x16, 0x04
MODULE = bytes(256)			# what is in its EEPROM is the firmware's business
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def modes(one, two, rest=0):
    """The register, with a mode for each cage"""
    return rest << 10 | one << 5 | two


class Switch(Sim):
    """The test is its firmware"""
    def sfrs(self, writes):
        for s, v in writes:
            self.poke(f"s:{s:#x}", [v])

    def write(self, addr, val):
        self.sfrs(reg_write(addr, val))

    def reg(self, addr):
        self.sfrs(zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
        return int.from_bytes(b"".join(self.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

    def links(self):
        """The ports with a link and the code of its speed, and those that the firmware has been told of since the last time"""
        up, speeds, changed = self.reg(UP), self.reg(0x63f4) << 32 | self.reg(0x63f0), self.reg(CHANGED)
        self.write(CHANGED, 0x3ff)
        return ({p: speeds >> 4 * p & 15 for p in range(10) if up >> (16 + p if p < 8 else p) & 1}, [p for p in range(10) if changed >> p & 1])

    def dark(self):
        """The cages without light, by their pins"""
        pins = self.reg(0x48)
        return [p for p, bit in LOS.items() if pins & bit]

    def sends(self):
        """The ports that a broadcast of the CPU's leaves by"""
        at = 0x8000 | (self.reg(0x7890) & 0x7ff) * 8
        self.poke("x:0x100", bytes((0, 0, 0, 0, len(BROADCAST), 0, 0, 0)) + BROADCAST)
        self.sfrs(zip(range(0xb3, 0xb8), (0x00, 0x01, at & 0xff, at >> 8, 9)))
        self.write(0x7850, 1)
        return sorted(p for _, p, _ in self.nic_read())


def registers(rtlsim, image):
    with Switch(image, board=BOARD, rtlsim=rtlsim, args=["--quiet"]) as sim:
        for r in SWITCH.items():
            sim.write(*r)
        sim.nic_capture()
        dark = sim.dark()
        sim.link(P)
        sim.sfp(1, MODULE)
        sim.sfp(2, MODULE)
        dark = dark, sim.dark()
        sim.link(ONE, speed="10g")
        sim.link(TWO, speed="2g5")
        got = sim.reg(MODES) & modes(OFF, OFF), sim.links(), sim.nic_inject(ONE, BROADCAST), sim.sends()
        check(got == (modes(OFF, OFF), ({P: 2}, [P]), False, [P]),
              f"out of reset, a module and a cable in both cages: neither has a link, and no frame passes there {got}")
        dark = *dark, sim.dark()
        check(dark == ([ONE, TWO], [ONE, TWO], []), f"their pins: no light from an empty cage, nor without a cable, and light with one {dark}")

        got = []
        for m in ((TEN, OFF), (TEN, GIG), (OFF, GIG), (TEN, OFF), (OFF, OFF)):
            sim.write(MODES, modes(*m))
            got.append(sim.links())
        want = [({P: 2, ONE: 4}, [ONE]), ({P: 2, ONE: 4, TWO: 5}, [TWO]), ({P: 2, TWO: 5}, [ONE]), ({P: 2, ONE: 4}, [TWO, ONE]), ({P: 2}, [ONE])]
        check(got == want, f"cage 1 on, 2 as well, 1 off, both changed at once, both off: each has a link while its own is on, and the firmware is told {got}")
        check(sim.dark() == [], f"their pins say light all the time {sim.dark()}")

        got = []
        for m in range(32):
            sim.write(MODES, modes(m, 31 - m))
            up = sim.links()[0]
            got.append((ONE in up, TWO in up))
        check(got == [(m != OFF, 31 - m != OFF) for m in range(32)], f"of the 32 modes only {OFF:#x} is off {[m for m in range(32) if not got[m][0]]}")

        sim.write(MODES, modes(TEN, TEN))
        sim.links()
        got = []
        for v in (modes(TEN, TEN), modes(TEN, TEN, 0x7ff), modes(TWO_AND_A_HALF, TEN, 0x7ff)):
            sim.write(MODES, v)
            got.append(sim.links())
        all_up = {P: 2, ONE: 4, TWO: 5}
        check(got == [(all_up, []), (all_up, []), (all_up, [ONE])], f"the same modes again, and the register's other bits: nothing happens. Another mode: the link goes and is back {got}")
        got = sim.nic_inject(ONE, BROADCAST), sim.nic_inject(TWO, BROADCAST), sim.sends()
        check(got == (True, True, [TWO, P, ONE]), f"with a link: frames pass, both ways {got}")

        sim.sfp(1)
        got = sim.links(), sim.dark(), sim.nic_inject(ONE, BROADCAST), sim.sends()
        check(got == (({P: 2, TWO: 5}, [ONE]), [ONE], False, [TWO, P]), f"cage 1's module pulled, its SerDes still on: no link there, and no light {got}")
        got = []
        for one in (OFF, TEN):
            sim.write(MODES, modes(one, TEN))
            got.append(sim.links())
        check(got == [({P: 2, TWO: 5}, [])] * 2, f"off and on with the cage empty: nothing happens {got}")
        sim.sfp(1, MODULE)
        got = sim.links(), sim.dark()
        check(got == ((all_up, [ONE]), []), f"the module back in: the link is, too {got}")
        sim.sfp(1, MODULE[1:] + b"\1")
        check(sim.links() == (all_up, []), "another one in its place: it keeps its link")

        sim.reset()
        sim.run(1)
        got = sim.reg(MODES) & modes(OFF, OFF), sim.links(), bool(sim.peek("s:0x88", 1)[0] & 2), sim.nic_inject(ONE, BROADCAST), sim.sends()
        check(got == (modes(OFF, OFF), ({P: 2}, []), False, False, [P]),
              f"a chip reset: both are off, neither has a link, no frame passes there, and no interrupt is left of it {got}")
        sim.write(MODES, modes(TEN, TEN))
        got = sim.links(), sim.nic_inject(ONE, BROADCAST), sim.sends()
        check(got == ((all_up, [TWO, ONE]), True, [TWO, P, ONE]), f"both on again: the links are back, and the firmware is told {got}")

        sim.write(MODES, modes(OFF, TEN))
        sim.link(ONE, False)
        sim.links()
        got = [sim.dark()]
        sim.write(MODES, modes(TEN, TEN))
        got.append(sim.links())
        sim.link(ONE, speed="1g")
        got.append(sim.links())
        check(got == [[ONE], ({P: 2, TWO: 5}, []), ({P: 2, TWO: 5, ONE: 2}, [ONE])], f"the cable pulled while it was off: no link when it is on, until the cable is back {got}")

    with Switch(image, board=PHYS, rtlsim=rtlsim, args=["--quiet"]) as sim:
        for p in (P, ONE, TWO):
            sim.link(p)
        got = [sim.links()]
        for m in (TEN, OFF):
            sim.write(MODES, modes(m, m))
            got.append(sim.links())
        up = {P: 2, ONE: 2, TWO: 2}
        check(got == [(up, [TWO, P, ONE]), (up, []), (up, [])], f"PHYs beside the chip in place of the cages: their links stay as they are {got}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-phy-") as d:
        image, sock, module = (os.path.join(d, f) for f in ("phy.bin", "s", "module.bin"))
        with open(module, "wb") as f:
            f.write(MODULE)
        first = b"".join(code(reg_write(*r)) for r in SWITCH.items())
        on, off = (code(reg_write(MODES, modes(m, m))) for m in (TEN, OFF))
        speed = code(zip((0xa2, 0xa3, 0xa0), (0x63, 0xf4, 1)))		# the image reads the speeds of ports 8 and 9
        write_image(image, first, on + speed, off + speed)
        registers(a.rtlsim, image)

        said, heard = wire(a.rtlsim, image, sock, ONE, "--trace-reg", "--sfp", f"1={module}", "--link", f"{ONE}=10g")
        check(heard == [1, 3, 5], f"--nic on cage 1, a frame while it is off, one while it is on, and so on: of 0 to 5, the CPU gets {heard}")
        speeds = [int(v, 16) for v in re.findall(rb"^R 63f4 -> ([0-9a-f]{8})", said, re.M)]
        check(speeds == [4, 0] * 3, f"... and the link has the speed that --link gives it, 10G {speeds}")

        got = port_mods(a.rtlsim, image, sock, "--sfp", f"1={module}", ports=(P, ONE, TWO))
        check(got == [[(ONE, True), (TWO, True)], [(ONE, False)], [(ONE, True)]] + [[(ONE, False)], [(ONE, True)]],
              f"--ofp, a module in cage 1, both switched on, off, and so on: both are taken down at first, and 1 comes up while it is on {got}")
        write_image(image, first, on, code(reg_write(RESET, 1)) + LOOP)
        got = port_mods(a.rtlsim, image, sock, "--sfp", f"1={module}", ports=(P, ONE, TWO))
        check(got == [[(ONE, True), (TWO, True)], [(ONE, False)], [(ONE, True)]] + [[(ONE, False)], [(ONE, True)]],
              f"... and with a chip reset in place of switching them off: the same {got}")
        write_image(image, first, HALT)
        with firmware(a.rtlsim, image, "--ofp", sock) as (p, _):
            ovs = Ovs(sock, ports=(P, ONE, TWO))
            got = [ovs.sync()]
            p.stdin.write(b"x")
            p.wait(PATIENCE)
            got.append(ovs.sync())
        check([sorted(x) for x in got] == [[(TWO, True), (ONE, True)], [(TWO, False), (ONE, False)]], f"... rtlsim ends: both are up again {got}")

        with open(BOARD) as f:
            board = json.load(f)
        next(p for p in board["ports"] if p["phys"] == ONE)["sfp"]["module"] = "module.bin"
        with open(os.path.join(d, "board.json"), "w") as f:
            json.dump(board, f)

        def cages(*args):
            """The cages that rtlsim says it has a cable in, and nothing else"""
            r = subprocess.run([a.rtlsim, "--image", image, "--cycles", "1000", "--quiet", *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, text=True)
            return [(int(p), int(c)) for p, c in re.findall(r"^rtlsim: port (\d) is SFP cage (\d)'s, which is empty", r.stderr, re.M)]
        both = ["--link", f"{ONE}=10g", "--link", f"{TWO}=1g", "--link", f"{P}=1g"]
        got = [cages(*args) for args in (both, ["--nic", sock, "--nic-port", str(ONE)], [*both, "--sfp", f"1={module}"],
                                         [*both, "--board", os.path.join(d, "board.json"), "--sfp", f"2={module}"], [])]
        check(got == [[(ONE, 1), (TWO, 2)], [(ONE, 1)], [(TWO, 2)], [], []],
              f"a cable in an empty cage, by --link or --nic-port: rtlsim says so, and nothing of one with a module, by --sfp or the board's {got}")
    print("test_sfp_link: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
