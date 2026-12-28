#!/usr/bin/env python3
"""test_negotiation.py - a copper port links at the best that both ends of its cable offer, without a firmware.

    tests/phy/test_negotiation.py [--rtlsim build/rtlsim]

The test sets a PHY's registers as RTLPlayground's port N speed and port N
duplex do, and reads the link and what the other end offers. Then:
- a port that nobody has set offers all it has: it links at the other end's
  speed, up to 2.5G, and lists the other end's offer; without a link it lists
  nothing. An other end with half duplex only, as a hub, gets that;
- a port that is set to one speed, or to half duplex, links so. If the other
  end doesn't have that, there is no link, and no frame passes;
- a setting counts when the negotiation starts anew, by any of the ways to do
  that: the link goes, it is back, and the firmware is told, once;
- with negotiation off, the link stays as it is. A cable test, which switches
  the PHY off by another register for a second, takes it down;
- a port of an SFP cage has no PHY, so nothing of this happens there;
- a port with a 10G PHY, by the board file, goes up to that. A board file with
  another speed is refused;
- --link and test control's link have an other end with half duplex only, too,
  and refuse a speed that there isn't;
- with --ofp, a port that has nothing in common with the other end is taken
  down on the switch, as if it was switched off, and up again after that.
"""
import argparse, json, os, subprocess, sys, tempfile
from test_port_off import BOARD, BROADCAST, CAGE, CHANGED, HERE, P, Q, SPEEDS, SWITCH, UP, Ovs, code, reg_write, wait
from rtlsim_ctl import Sim, SimError

ABILITIES = ("10h", "10f", "100h", "100f", "1000f", "2500f", "5000f", "10000f")
LINKED = {0: "10", 1: "100", 2: "1000", 5: "2500", 6: "5000", 4: "10000"}		# the speed codes
OTHER_ENDS = {"10m": 2, "100m": 4, "1g": 5, "2g5": 6, "5g": 7, "10g": 8}		# how many of the abilities each has
AN, CONTROL, POWER = (7, 0), (31, 0xa400), (31, 0xa610)
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def phy(p, reg, val):
    """The SFRs a firmware writes for a PHY's register (MMD, address)"""
    (mmd, addr), mask = reg, 1 << p
    return list(zip((0xc2, 0xc3, 0xc4, 0xc5, 0xa6, 0xa7, 0xa0), (addr >> 8, addr & 0xff, mmd << 3 | mask >> 8, mask & 0xff, val >> 8, val & 0xff, 11)))


def port_speed(p, speed, start=True):
    """... and for port N speed, in RTLPlayground's order (phy_set_speed()); without its last write, the start"""
    if speed == "auto":
        w = phy(p, (7, 0x10), 0x15e1) + phy(p, (7, 0x20), 0x6081) + phy(p, (31, 0xa412), 0x0200)
        return w + (phy(p, AN, 0x3200) if start else [])
    low = {"10h": 0x1421, "10f": 0x1441, "10": 0x1461, "100h": 0x1481, "100f": 0x1501, "100": 0x1581}.get(speed, 0x1401)
    high = {"2500": 0x6081, "5000": 0x6101, "10000": 0x7001}.get(speed, 0x6001)
    w = phy(p, AN, 0x2000) + phy(p, (7, 0x20), high) + phy(p, (7, 0x10), low) + phy(p, (31, 0xa412), 0x0200 if speed == "1000" else 0)
    return w + (phy(p, AN, 0x3000) if start else [])


class Bench:
    def __init__(self, sim, port):
        self.sim, self.port = sim, port

    def write(self, writes):
        for s, v in writes:
            self.sim.poke(f"s:{s:#x}", [v])

    def reg(self, addr):
        self.write(zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
        return int.from_bytes(b"".join(self.sim.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

    def phy(self, reg):
        self.write(zip((0xc2, 0xc3, 0xc4, 0xa5, 0xa0), (reg[1] >> 8, reg[1] & 0xff, reg[0] << 3, self.port, 9)))
        return int.from_bytes(self.sim.peek("s:0xa6", 1) + self.sim.peek("s:0xa7", 1), "big")

    def link(self):
        """The port's link, None or its speed and duplex, by the switch's registers and by the PHY's, which have to agree"""
        up, said = self.reg(UP) >> (16 + self.port) & 1, self.phy((31, 0xa434))
        speed = self.reg(SPEEDS) >> 4 * self.port & 15
        if bool(said & 4) != bool(up) or up and (said >> 7 & 0xc | said >> 4 & 3) != speed:
            return f"the switch says {up}, {speed}, the PHY {said:#06x}"
        return LINKED[speed] + "hf"[said >> 3 & 1] if up else None

    def others(self):
        """What the other end offers, as port N show reads it"""
        low, gig, high = self.phy((7, 0x13)), self.phy((31, 0xa414)), self.phy((7, 0x21))
        has = [low >> b & 1 for b in range(5, 9)] + [gig >> 11 & 1] + [high >> b & 1 for b in (5, 6, 11)]
        return [a for a, h in zip(ABILITIES, has) if h]

    def told(self):
        """Is there a link change that the firmware hasn't taken yet?"""
        changed = self.reg(CHANGED) >> self.port & 1
        self.write(reg_write(CHANGED, 0x3ff))
        return bool(changed)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-phy-") as d:
        image = os.path.join(d, "phy.bin")

        def write_image(program):
            with open(image, "wb") as f:
                f.write(b"\x00\x40" + program)

        def start(board=BOARD):
            return Sim(image, board=board, rtlsim=a.rtlsim, args=["--quiet"])
        write_image(b"\x00\x80\xfd")		# nop, sjmp to the nop
        with start() as sim:
            b = Bench(sim, P)
            for r in SWITCH.items():
                b.write(reg_write(*r))

            def cable(other):
                sim.link(P, other is not None, other)

            def expect(link, others, msg):
                got = b.link(), b.others()
                check(got == (link, others), f"{msg} {got}")

            got = [b.phy(r) for r in (AN, (7, 0x10), (7, 0x20), CONTROL)]
            check(got == [0x3000, 0x15e1, 0x6081, 0x1140], "a port that nobody has set: its registers as on a real one ("
                  + ", ".join(f"{v:#06x}" for v in got) + ")")
            expect(None, [], "no cable: no link, and nothing of an other end")
            for other, n in OTHER_ENDS.items():
                cable(other)
                expect(ABILITIES[min(n, 6) - 1], list(ABILITIES[:n]), f"the other end does up to {other}:")
            for other, n in (("10m-half", 1), ("100m-half", 3)):
                cable(other)
                expect(ABILITIES[n - 1], list(ABILITIES[:n:2]), f"the other end does {other}:")
            got = []
            for other in ("100m", "2g5"):
                cable(other)
                got.append(b.phy((7, 0x13)))
            check(got == [0x41e1, 0xd1e1], f"the other end's first page, up to 100m and up to 2g5: {got[0]:#06x}, {got[1]:#06x}")
            cable(None)
            expect(None, [], "the cable pulled: nothing of an other end")

            cable("2g5")
            for speed, link, sees in (("10h", "10h", 4), ("10f", "10f", 4), ("10", "10f", 4), ("100h", "100h", 4), ("100f", "100f", 4),
                                      ("100", "100f", 4), ("1000", "1000f", 6), ("2500", "2500f", 6), ("5000", None, 0), ("10000", None, 0),
                                      ("auto", "2500f", 6)):		# at 10M and 100M it sees no more than those of the other end
                b.told()
                before = b.link()
                b.write(port_speed(P, speed, start=False))
                early = b.told()
                b.write(port_speed(P, speed)[-7:])
                expect(link, list(ABILITIES[:sees]), f"the port set to {speed}, the other end up to 2g5:")
                got = early, b.told(), b.told()
                check(got == (False, bool(before or link), False), f"... the firmware is told once the negotiation starts, if there was or is a link {got}")
            for speed, other, link in (("100h", "100m-half", "100h"), ("100f", "100m-half", None), ("10", "100m-half", "10h"),
                                       ("1000", "100m", None), ("1000", "1g", "1000f"), ("2500", "1g", None), ("100", "10m", None), ("10", "100m", "10f"),
                                       ("5000", "10g", None), ("10000", "10g", None)):		# its PHY hasn't these two
                b.write(port_speed(P, speed))
                cable(other)
                got = b.link(), bool(b.others()), sim.nic_inject(P, BROADCAST)
                check(got == (link, link is not None, link is not None),
                      f"the port set to {speed}, the other end {other}: the link, is an offer listed, does a frame come in? {got}")
            cable("2g5")
            b.write(port_speed(P, "auto"))
            sim.link(Q)
            check(Bench(sim, Q).link() == "1000f", "the port next to it has kept its own link")

            for name, writes in (("0's bit 9 in MMD 7", phy(P, AN, 0x3200)), ("0xa400's bit 9", phy(P, CONTROL, 0x1340)),
                                 ("negotiation off and on", phy(P, AN, 0x2000) + phy(P, AN, 0x3000)),
                                 ("the same by 0xa400", phy(P, CONTROL, 0x0140) + phy(P, CONTROL, 0x1140)),
                                 ("the PHY off and on", phy(P, POWER, 0x2858) + phy(P, POWER, 0x2058)),
                                 ("the same by 0xa400", phy(P, CONTROL, 0x1940) + phy(P, CONTROL, 0x1140))):
                b.write(port_speed(P, "auto"))
                b.told()
                b.write(port_speed(P, "100h", start=False)[7:])		# its negotiation stays on
                before = b.link(), b.told()
                b.write(writes)
                got = before, b.link(), b.told(), b.phy(AN), b.phy(CONTROL)
                check(got == (("2500f", False), "100h", True, 0x3000, 0x1140), f"a setting, then {name}: it counts from there {got}")

            b.write(port_speed(P, "auto"))
            b.told()
            b.write(phy(P, CONTROL, 0x0140) + port_speed(P, "100h", start=False)[7:] + phy(P, CONTROL, 0x0340))
            got = b.link(), b.told()
            check(got == ("2500f", False), f"negotiation off, a setting, and a start: the link stays as it is {got}")
            b.write(phy(P, CONTROL, 0x1140) + port_speed(P, "auto"))
            b.told()
            steps = []
            for v in (0x0940, 0x0140, 0x1340):		# RTLPlayground's cabletest: off for a second, the test itself, and as before
                b.write(phy(P, CONTROL, v))
                steps.append((b.link(), b.told()))
            check(steps == [(None, True), (None, False), ("2500f", True)], f"a cable test: no link until it ends {steps}")

            sim.link(CAGE, speed="10g")
            c = Bench(sim, CAGE)
            c.told()
            c.write(port_speed(CAGE, "100h") + phy(CAGE, CONTROL, 0x0940))
            got = c.reg(UP) >> 8 & 1, c.reg(0x63f4) & 15, c.told(), c.others()
            check(got == (1, 4, False, []), f"the same registers of a cage's port: its link stays {got}")
            sim.link(CAGE, speed="100m-half")
            check(c.reg(0x63f4) & 15 == 1, "a cage's port has no duplex: 100m-half is 100m there")
        with Sim(image, board=BOARD, rtlsim=a.rtlsim, args=["--quiet", "--link", f"{P}=10m-half", "--link", f"{Q}=100m-half"]) as sim:
            got = [Bench(sim, p).link() for p in (P, Q)]
            check(got == ["10h", "100h"], f"--link with 10m-half and 100m-half, before anything is set {got}")
            try:
                sim.link(P, speed="3g")
                said = ["(it took it)"]
            except SimError as e:
                said = [str(e)]
        said.append(subprocess.run([a.rtlsim, "--image", image, "--link", f"{P}=3g", "--cycles", "1"], capture_output=True, text=True).stderr)
        check(all("10m-half" in s and "100m-half" in s for s in said), f"a speed that there isn't is refused, by link and by --link: {[s.strip() for s in said]}")


        with open(BOARD) as f:
            board = json.load(f)
        ten = os.path.join(d, "board.json")

        def write_board(speed):
            next(p for p in board["ports"] if p["phys"] == P)["speed"] = speed
            with open(ten, "w") as f:
                json.dump(board, f)
        write_board("10g")
        with start(ten) as sim:
            b, got = Bench(sim, P), []
            check(b.phy((7, 0x20)) == 0x7181, f"a port with a 10G PHY offers 10G and 5G, too ({b.phy((7, 0x20)):#06x})")
            for other in ("5g", "10g"):
                sim.link(P, speed=other)
                got.append((b.link(), b.others()))
            for speed in ("auto", "5000", "10000"):		# this auto is the older firmware's, which offers up to 2.5G
                b.write(port_speed(P, speed))
                got.append((b.link(), b.others()))
            want = [(link, list(ABILITIES[:n])) for link, n in (("5000f", 7), ("10000f", 8), ("2500f", 8), ("5000f", 8), ("10000f", 8))]
            check(got == want, f"... and links at 5G and 10G with an other end that has them, at 2.5G if it offers no more {[g[0] for g in got]}")
        write_board("2g5")
        with start(ten) as sim:
            b = Bench(sim, P)
            sim.link(P, speed="10g")
            check(b.link() == "2500f", f"one with \"speed\": \"2g5\" is as one without {b.link()}")
        write_board("1g")
        r = subprocess.run([a.rtlsim, "--image", image, "--board", ten, "--cycles", "1"], capture_output=True, text=True)
        check(r.returncode == 1 and '"speed" is "2g5" or "10g"' in r.stderr, f"a board file with another speed is refused: {r.stderr.strip()}")

        # the image sets port P to 2.5G only and back, for 0.3 s each; the other end does 1G, or 2.5G
        sock = os.path.join(d, "s")
        write_image((loop := code(port_speed(P, "2500")) + wait(300) + code(port_speed(P, "auto")) + wait(300)) + bytes((0x80, 256 - len(loop) - 2)))
        for args, what, want in (([], "1G", True), (["--link", f"{P}=2g5"], "2.5G", False)):
            with subprocess.Popen([a.rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", "--ofp", sock, *args],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as p:
                ovs = Ovs(sock, p, ())
                try:
                    ovs.run(1.6)
                finally:
                    p.terminate()
                    p.wait()
            ups = [down for q, down in ovs.asked if q == P]
            check({q for q, _ in ovs.asked} == ({P} if want else set()) and (not want or ups[:3] == [True, False, True]),
                  f"--ofp, the port set to 2.5G and back, the other end up to {what}: the switch is asked to take it down "
                  + ("and up in turn" if want else "at no time") + f" {ovs.asked}")
    print("test_negotiation: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
