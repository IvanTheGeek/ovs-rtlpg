#!/usr/bin/env python3
"""test_one_end.py - a port that has no link while what is on it keeps its own, without a firmware.

    tests/phy/test_one_end.py [--rtlsim build/rtlsim]

There are two ways to that, both seen on an RTL8372. A copper module in an SFP
cage has a PHY of its own, which holds the link with the cable's other end
whatever the switch does. And the chip can force the link of a port's MAC down
(register 0x6344, and 4 on for each port), of which the PHY or SerDes knows
nothing. The test sets the registers as a firmware does:
- with a copper module the port links at the module's speed, whatever the other
  end has, and only in the SerDes's mode for that. Without a cable it doesn't. A
  fiber module in its place, or a DAC, goes by the other end's speed again;
- forced down, a port has no link, copper or cage, and the firmware is told, once.
  It is back with the force gone, or with the link forced up, or after a chip reset.
  The register's other bits change nothing. A copper port's PHY says all the while
  what it has with the cable's other end;
- no frame passes a port that is down in either way, in or out;
- with --ofp the port stays up on the switch and passes nothing, in or out, by its
  OpenFlow settings. Only if the cable's other end is to lose its link, too, it
  goes down. A port that somebody else has taken down stays so;
- Open vSwitch lets spanning tree's frames in all the same, so there is a flow that
  drops what such a port gets, ahead of all others, and also before it has a cable;
- with --nic the wire is dead meanwhile, and rtlsim doesn't say of a copper module
  that it is made for another speed.
"""
import argparse, os, re, struct, subprocess, sys, tempfile
import test_sfp_link
from test_negotiation import ABILITIES, Bench, port_speed
from test_port_off import BOARD, BROADCAST, HALT, HERE, P, SWITCH, code, firmware, port_mods, reg_write, wire, write_image
from test_sfp_link import LOOP, MODES, OFF, ONE, RESET, TWO, Switch, check, modes
from test_sfp_speed import GIG, TEN, module
sys.path[:0] = [os.path.join(HERE, "../../tools"), os.path.join(HERE, "../ofp")]
import mksfp, test_ofp

FORCE, IDLE, DOWN, UP = 0x6344, 0x194, 0x195, 0x197		# the register of port 0's MAC; not forced, as an RTL8372 has it, and forced


def force(port, val):
    return FORCE + 4 * port, val


def down(port):
    return code(reg_write(*force(port, DOWN)))


def registers(rtlsim, image):
    with Switch(image, board=BOARD, rtlsim=rtlsim, args=["--quiet"]) as sim:
        for r in SWITCH.items():
            sim.write(*r)
        sim.nic_capture()
        sim.link(P)
        sim.write(MODES, modes(TEN, OFF))
        sim.links()

        copper = mksfp.eeprom("10g", copper=True)
        sim.sfp(1, copper)
        got = [sim.links()]
        for speed in ("100m-half", "1g", "2g5", "10g", None):
            sim.link(ONE, speed=speed)
            got.append(sim.links()[0])
        both, one = {P: 2, ONE: 4}, {P: 2}
        check(got == [(one, []), *[both] * 5],
              f"a copper module for 10G, without a cable, and then with one to half duplex, 1G, 2.5G, 10G, and any: a link at 10G {got}")
        got = []
        for m in (GIG, OFF, TEN):
            sim.write(MODES, modes(m, OFF))
            got.append((*sim.links(), sim.nic_inject(ONE, BROADCAST), sim.sends()))
        check(got == [(one, [ONE], False, [P]), (one, [], False, [P]), (both, [ONE], True, [P, ONE])],
              f"the port at 1G, off, and at 10G: a link, and frames both ways, at 10G alone, and the firmware is told {got}")
        got, fiber = [], mksfp.eeprom("10g")
        sim.link(ONE, speed="1g")
        for eeprom in (fiber, fiber[:2] + b"\x21" + fiber[3:], copper, None):		# 0x21: a DAC's connector
            sim.sfp(1, eeprom)
            got.append(sim.links())
        check(got == [(one, [ONE]), (one, []), (both, [ONE]), (one, [ONE])],
              f"1G at the other end, a fiber module for 10G, a DAC, the copper one again, and none: a link with the copper one {got}")

        sim.sfp(1, module(103))
        sim.link(ONE, speed="10g")
        sim.links()
        for port, there, rest in (P, both, {ONE: 4}), (ONE, both, one):
            got = []
            for v in (IDLE, DOWN, DOWN | 0x60, IDLE, DOWN, UP, UP & ~1, 0):
                sim.write(*force(port, v))
                got.append((*sim.links(), sim.nic_inject(port, BROADCAST), port in sim.sends(), sim.reg(FORCE + 4 * port) == v))
            up, down = (there, [], True, True, True), (rest, [], False, False, True)
            want = [up, (rest, [port], *down[2:]), down, (there, [port], *up[2:]), (rest, [port], *down[2:]), (there, [port], *up[2:]), up, up]
            check(got == want, f"port {port}'s MAC, its link forced down, with other bits, free, down, up, free, and 0: no link and no frame while it is forced "
                               f"down, and the firmware is told {got}")
        sim.write(*force(P, DOWN))
        sim.links()
        got = []
        for up in (False, True):
            sim.link(P, up)
            got.append(sim.links())
        sim.write(*force(P, IDLE))
        got.append(sim.links())
        check(got == [({ONE: 4}, []), ({ONE: 4}, []), (both, [P])], f"the cable pulled while it is forced down, and back: a link once it is free {got}")
        sim.write(*force(P, DOWN))
        sim.write(*force(ONE, DOWN))
        sim.links()
        sim.reset()
        sim.run(1)
        got = sim.links(), sim.reg(FORCE + 4 * P)
        sim.write(MODES, modes(TEN, OFF))
        got = *got, sim.links()
        check(got == ((one, []), 0, (both, [ONE])),
              f"both forced down, and a chip reset: port {P} has its link again, and {ONE} once its SerDes is on, and no interrupt is left {got}")

        phy, got = Bench(sim, P), []
        sim.write(*force(P, DOWN))
        for speed in ("100m-half", None, "2g5", "1g"):
            sim.link(P, speed is not None, speed)
            got.append((phy.phy((31, 0xa434)), phy.others()))
        phy.write(port_speed(P, "100"))
        got.append((phy.phy((31, 0xa434)), phy.others()))
        phy.write(port_speed(P, "auto"))
        want = [(0x0014, ["10h", "100h"]), (0x0600, []), (0x021c, list(ABILITIES[:6])), (0x002c, list(ABILITIES[:5])), (0x001c, list(ABILITIES[:4]))]
        check(got == want, f"its PHY knows nothing of that: with an other end up to 100M half duplex, without a cable, with one up to 2.5G and up to 1G, and set "
                           f"to 100M itself, it says what link it has {[f'{status:#06x}' for status, _ in got]}")
        sim.write(*force(P, IDLE))
        check(sim.links() == (both, [P]), "free again: the link is there")


def switch(rtlsim, image, sock, d):
    first = b"".join(code(reg_write(*r)) for r in SWITCH.items())
    at_ten, at_gig, off = (code(reg_write(MODES, modes(m, OFF))) for m in (TEN, GIG, OFF))
    paths = {}
    for name, eeprom in ("copper", mksfp.eeprom("10g", copper=True)), ("fiber", module(103)):
        paths[name] = os.path.join(d, name)
        with open(paths[name], "wb") as f:
            f.write(eeprom)
    copper, fiber = (("--sfp", f"1={path}") for path in paths.values())
    ports = P, ONE, TWO

    write_image(image, first, at_ten, at_gig)
    got = port_mods(rtlsim, image, sock, *copper, ports=ports)
    check(got == [[(ONE, "deaf"), (TWO, True)], [(ONE, False)], [(ONE, "deaf")], [(ONE, False)], [(ONE, "deaf")]],
          f"--ofp, a copper module, the port off, at 10G, 1G, 10G and 1G: it is up on the switch, and passes something at 10G alone {got}")
    got = wire(rtlsim, image, sock, ONE, *copper, "--link", f"{ONE}=2g5")
    check(got[1] == [1, 3, 5] and b"another speed" not in got[0],
          f"--nic there, with 2.5G at the other end, and a frame at each: the CPU gets those at 10G, 1, 3 and 5 {got[1]}")

    got, links = [], [x for p in ports for x in ("--link", f"{p}=up")]
    for sfp, regs in (copper, off), (copper, at_ten), (fiber, off), (fiber, at_ten), (fiber, at_ten + down(ONE) + down(P)), (fiber, down(ONE)):
        write_image(image, first + regs, HALT)
        flows = subprocess.run([rtlsim, "--image", image, "--board", BOARD, "--print-flows", "--quiet", *sfp, *links],
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout
        tops = re.findall(r"^table=0,priority=(\d+)(.*)$", flows, re.M)
        got.append([rest for priority, rest in tops if int(priority) > max(int(p) for p, r in tops if "actions=drop" not in r)])
    drop = {p: f",in_port={p + 1} actions=drop" for p in ports}
    check(got == [[drop[ONE]], [], [], [], [drop[P], drop[ONE]], []],
          f"the flows ahead of all others, with a copper module, off and at 10G, a fiber one, the same, and with the MACs of {ONE} and {P} forced "
          f"down, at 10G and off: what comes in is dropped where the port alone is down {got}")

    write_image(image, first, down(P), code(reg_write(*force(P, IDLE))))
    got = port_mods(rtlsim, image, sock)
    check(got == [[], [(P, "deaf")], [(P, False)], [(P, "deaf")], [(P, False)]],
          f"port {P}'s MAC forced down and free, twice: the port is up, and passes nothing while it is forced {got}")
    write_image(image, first, down(P), code(reg_write(RESET, 1)) + LOOP)
    got = port_mods(rtlsim, image, sock)
    check(got == [[], [(P, "deaf")], [(P, False)], [(P, "deaf")], [(P, False)]], f"... and with a chip reset in place of the latter: the same {got}")
    write_image(image, first, down(P), code(reg_write(*force(P, IDLE))))
    got = port_mods(rtlsim, image, sock, down=(P,))
    check(got == [[], [(P, "config 0x25")], [(P, True)], [(P, "config 0x25")], [(P, True)]], f"... of a port that somebody else has taken down: it stays down {got}")

    write_image(image, first, down(P), code(reg_write(*force(P, IDLE))))
    with firmware(rtlsim, image, "--ofp", sock) as (_, step):
        ovs, got = test_ofp.connect(sock), []
        for change in (lambda: ovs.send(test_ofp.PORT_STATUS, struct.pack("!B7xI28xII24x", 2, P + 1, 0, 1)), step,
                       lambda: ovs.send(test_ofp.PORT_STATUS, struct.pack("!B7xI28xII24x", 2, P + 1, 0, 0)), step):
            change()
            ovs.sync()
            got.append(max((priority, match) for table, priority, match in ovs.flows if table == 0)[1] == struct.pack("!HHII", 1, 12, test_ofp.IN_PORT, P + 1))
    check(got == [False, True, True, False],
          f"the port without a cable, its MAC forced down, the cable, and the MAC free: the flow is there from the second to the third {got}")

    write_image(image, first + at_ten + down(ONE), off, at_ten, code(reg_write(*force(ONE, IDLE))), down(ONE))
    got = port_mods(rtlsim, image, sock, *fiber, ports=ports)
    check(got == [[(ONE, "deaf"), (TWO, True)], [(ONE, True)], [(ONE, "deaf")], [(ONE, False)], [(ONE, "deaf")]],
          f"a fiber module, the MAC forced down, the SerDes off as well, on, the MAC free, and forced: down on the switch while the SerDes is off {got}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-phy-") as d:
        image = os.path.join(d, "phy.bin")
        write_image(image, b"")
        registers(a.rtlsim, image)
        switch(a.rtlsim, image, os.path.join(d, "s"), d)
    print("test_one_end: " + ("ALL PASS" if not test_sfp_link.failures else f"{test_sfp_link.failures} FAILED"))
    return 1 if test_sfp_link.failures else 0


if __name__ == "__main__":
    sys.exit(main())
