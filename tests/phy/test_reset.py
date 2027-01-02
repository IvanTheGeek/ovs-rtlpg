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
That chip, an RTL8224, has a reset of its own, a GPIO pin, if the board file
names it. The firmware pulls the pin down and up again at its start:
- while it is low the four ports have no link, whatever their PHYs are told, and
  the switch's own ports keep theirs;
- then they offer all they have, and link by that;
- a pin that is an input is up, also if the firmware's reset made it one;
- with --ofp, the switch is asked to take the four ports down and up.
"""
import argparse, json, os, sys, tempfile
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


def level(pin, high):
    """What an output pin of the switch chip has, as RTLPlayground's gpio_output() writes it"""
    return reg_write(0x3c + pin // 32 * 4, high << pin % 32)


def output(pin, on=1):
    """... and that it is an output, or an input. gpio_output_setup() writes the level first"""
    return reg_write(0x4c + pin // 32 * 4, on << pin % 32)


def second_chip(rtlsim, image, d):
    """An RTL8224 whose reset is the first or the last pin of either half, and one whose board file doesn't name it"""
    with open(RTL8373) as f:
        board = json.load(f)
    path = os.path.join(d, "board.json")
    for pin in (0, 31, 32, 63, None):
        board["chips"] = [{"type": "rtl8224"} if pin is None else {"type": "rtl8224", "reset_gpio": pin}]
        with open(path, "w") as f:
            json.dump(board, f)
        wired, name = pin or 0, "a board without that pin" if pin is None else f"the RTL8224's reset on pin {pin}"
        with Sim(image, board=path, rtlsim=rtlsim, args=["--quiet"]) as sim:
            ports = {p: Bench(sim, p) for p in (0, 3, 4, 7)}
            for p, b in ports.items():
                sim.link(p, speed="2g5")
                b.write(port_speed(p, "100f") + phy(p, (30, 0x141), 0x80aa))
            b = ports[0]

            def links():
                return [b.link() for b in ports.values()]

            def registers():
                return [[b.phy(r) for r in REGISTERS] for b in ports.values()]
            was, slow = registers(), ["100f"] * 4
            b.write(level(wired, 0) + output(wired ^ 1) + output(wired ^ 32))
            got = links()
            check(got == slow and registers() == was, f"{name}: low but an input, and two others low: nothing changes {got}")
            b.write(output(wired))
            held = links()
            b.write(port_speed(0, "10f") + power(OFF, 3) + power(ON, 3))
            still = links()
            b.write(level(wired, 1))
            up, regs = links(), registers()
            want = [[None, None, *slow[2:]]] * 2 + [["2500f", "2500f", *slow[2:]]]
            if pin is None:
                want = [slow, ["10f", *slow[1:]], ["10f", *slow[1:]]]
            check([held, still, up] == want, f"{name}: the four ports while it is low, told something meanwhile, and once it is up {[held, still, up]}")
            if pin is not None:
                check(regs == [START] * 2 + was[2:], f"... the RTL8224's registers are as at power-on, and the switch's own as they were "
                      + " ".join(f"{r:#06x}" for r in regs[0]))
                b.write(port_speed(0, "100f") + level(wired, 0))
                held = links()
                sim.reset()
                got = links()
                check((held, got) == ([None, None, *slow[2:]], ["2500f", "2500f", *slow[2:]]), f"... low as the switch chip is reset: up again by that {[held, got]}")
    board["chips"] = [{"type": "rtl8224", "reset_gpio": 36}]
    with open(path, "w") as f:
        json.dump(board, f)
    write_image(image, code(level(36, 1) + output(36)), code(level(36, 0)), code(level(36, 1)))
    got = [sorted(g) for g in port_mods(rtlsim, image, os.path.join(d, "s"), "--board", path, ports=range(8))]
    took = [[(p, down) for p in range(4)] for down in (True, False)]
    check(got == [[], *took, *took], f"--ofp: the switch is asked to take the four ports down and up {got}")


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
        second_chip(a.rtlsim, image, d)
    print("test_reset: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
