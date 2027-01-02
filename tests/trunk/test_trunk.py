#!/usr/bin/env python3
"""test_trunk.py - trunk groups, link aggregation (src/sys/trunk.h), without a firmware.

    tests/trunk/test_trunk.py [--rtlsim build/rtlsim]

Ports 6 and 7 are a group. The test sets the registers as a firmware does and
follows frames through the flows that rtlsim makes of them (tests/flows.py):

- a flooded frame goes out of one of the two, and one that came in on either
  isn't sent to the other;
- so does one to an address that is known on one of them, and one from that
  address is known on both, by an LACP frame too, which the chip keeps; but once
  its port has no link, not on the other: the next frame from there takes the
  address to that one;
- a group's port that STP blocks isn't among those to pick from, nor is one that
  has no link at its own end alone, which Open vSwitch has as up. And a group
  whose ports are tagged gets its one frame with the tag;
- so for a snooped multicast group, kept by its IP or by its MAC address.

The frames that rtlsim switches by itself take the lowest port with a link: the
CPU's own, but not those for ports that the CPU names, and another switch's
loop probe.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from flows import BOARD, LOOP, PORTS, SWITCH, compiled, follow, sfrs, write_image
from rtlsim_ctl import Sim

P, A, B = 4, 6, 7		# physical: a port on its own, the group's
GROUP_1, GROUP_2, STATES, VLAN, FORCE = 0x4f38, 0x4f3c, 0x5310, 0x5cb8, 0x6344
TRUNK = {GROUP_1: 1 << A | 1 << B}
ALL, MAC = "ff:ff:ff:ff:ff:ff", "02:00:00:00:00:aa"
# the L2 table's entry for MAC in VLAN 1 on port A; for 239.1.2.3, members A and B, with groups looked up by IP; and for
# that group's MAC, looked up as such
KNOWN = [(0x5cb8, 0x000000aa), (0x5cbc, (A & 3) << 30 | 1 << 29 | 1 << 16 | 0x0200), (0x5cc0, 7 << 2 | A >> 2), (0x5cac, 4 << 8 | 3)]
SNOOPED = [(0x5cb8, 0), (0x5cbc, (TRUNK[GROUP_1] & 3) << 30 | 0x1f010203), (0x5cc0, TRUNK[GROUP_1] >> 2), (0x5cac, 4 << 8 | 3), (0x5350, 8)]
SNOOPED_MAC = [(0x5cb8, 0x5e010203), (0x5cbc, (TRUNK[GROUP_1] & 3) << 30 | 1 << 29 | 1 << 16 | 0x0100), *SNOOPED[2:4]]
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-trunk-") as d:
        image = os.path.join(d, "regs.bin")

        def switch(regs, entries=(), links=()):
            return compiled(a.rtlsim, image, [*{**SWITCH, **regs}.items(), *entries], args=[x for p in links for x in ("--link", f"{p}=1g")])

        def goes(flows, port, dst=ALL, src="02:00:00:00:00:01"):
            """To whom and with which VID, the CPU left out: the same as a set, or None if somebody gets it twice"""
            got = [x for x in follow(flows, port, dst, src=src) if x[0] not in ("cpu", "learn")]
            return set(got) if len(got) == len(set(got)) else None

        alone = {(p, None) for p in PORTS if p not in (A, B)}
        plain, trunk = switch({}), switch(TRUNK)
        check(goes(plain, P) == {(p, None) for p in PORTS if p != P}, "without a group, a flooded frame goes out of every other port")
        got = goes(trunk, P)
        check(got == alone - {(P, None)} | {((A, B), None)}, f"with one, out of one of its ports {got}")
        for p in (A, B):
            got = goes(trunk, p)
            check(got == alone, f"in on port {p}, a port of the group: not to the other {got}")
        got = goes(switch({**TRUNK, STATES: 0xfffff & ~(2 << 2 * A)}), P)
        check(got == alone - {(P, None)} | {(B, None)}, f"port {A} blocked by STP: out of port {B} {got}")
        down = [{FORCE + 4 * p: 0x195 for p in ports} for ports in ((A,), (B,), (A, B))]		# their MACs' links forced down
        got = [[goes(switch({**TRUNK, **regs}, entries, PORTS), P, to) for regs in down] for to, entries in ((ALL, ()), (MAC, KNOWN))]
        others = alone - {(P, None)}
        check(got == [[others | {(B, None)}, others | {(A, None)}, others], [{(B, None)}, {(A, None)}, set()]],
              f"port {A} down at its own end alone, port {B}, and both: out of the other one, or of none, a flooded frame and one to an address known there {got}")
        got = goes(switch({**TRUNK, VLAN: SWITCH[VLAN] & ~(TRUNK[GROUP_1] << 10)}), P)
        check(got == alone - {(P, None)} | {((A, B), 1)}, f"the group's ports tagged in the VLAN: one frame with the tag {got}")
        got = goes(switch({GROUP_1: 1 << 5 | 1 << 8, GROUP_2: 1 << A | 1 << B}), P)
        check(got == {(3, None), ((5, 8), None), ((A, B), None)}, f"two groups: one frame to each {got}")

        known = switch(TRUNK, KNOWN)
        check(goes(known, P, MAC) == {((A, B), None)}, f"to an address known on port {A}: out of one of the group's")
        got = goes(switch({**TRUNK, STATES: 0xfffff & ~(2 << 2 * A)}, KNOWN), P, MAC)
        check(got == {(B, None)}, f"the same, port {A} blocked by STP: out of port {B} {got}")
        check(goes(known, B, MAC) == set(), f"the same, in on port {B}: nowhere, the group is where it came from")
        learns = [p for p in PORTS if ("learn", 1) in follow(known, p, ALL, src=MAC)]
        check(learns == [p for p in PORTS if p not in (A, B)], f"the address is known on both, and learned anew elsewhere: ports {learns}")
        lacp = switch({**TRUNK, 0x4ed4: 0x10, 0x6724: 9}, KNOWN)		# trapped to the CPU
        got = [p for p in PORTS if ("learn", 1) in follow(lacp, p, "01:80:c2:00:00:02", src=MAC)]
        check(got == learns, f"so for its LACP frames, which the CPU gets: ports {got}")
        static = [*KNOWN[:2], (KNOWN[2][0], 1 << 16 | KNOWN[2][1]), KNOWN[3]]
        got = [[p for p in PORTS if ("learn", 1) in follow(switch(TRUNK, e, up), p, ALL, src=MAC)]
               for e, up in ((KNOWN, (P, A, B)), (KNOWN, (P, B)), (KNOWN, (P,)), (static, (P, B)))]
        check(got == [learns, [p for p in PORTS if p != A], learns, learns],
              f"port {A} without a link: learned anew on port {B}, but not a static one, nor if port {B} has none either {got}")
        got = goes(switch(TRUNK, KNOWN, (P, B)), P, MAC)
        check(got == {((A, B), None)}, f"a frame to it then: out of one of the group's, as before {got}")
        got = [x[3] for x in switch(TRUNK, SNOOPED) if ["nw_dst", "239.1.2.3"] in x[2] and x[3] != ["drop"]]
        check(got and all(x == ["pop_vlan", f"bundle(symmetric_l4,0,hrw,ofport,members:{A + 1},{B + 1})"] for x in got),
              f"a snooped group on both ports: out of one {got[:1]}")
        got = goes(switch(TRUNK, SNOOPED_MAC), P, "01:00:5e:01:02:03")
        check(got == {((A, B), None)}, f"the same, kept by the group's MAC {got}")

        # what rtlsim switches by itself
        write_image(image, {}, LOOP)
        with Sim(image, board=BOARD, rtlsim=a.rtlsim, args=["--quiet"]) as sim:
            def reg(addr, val):
                for s, v in sfrs(addr, val):
                    sim.poke(f"s:{s:#x}", [v])

            def leaves():
                return sorted(p for _, p, _ in sim.nic_read())

            def cpu_sends(pmask=None, to=ALL):
                """A frame of the CPU's: switched, or for the ports of a mask, in the CPU tag behind the MACs"""
                f = bytes.fromhex(to.replace(":", "")) + b"\x02\0\0\0\0\x99" + (b"" if pmask is None else b"\x88\x99\x04\0\0\0" + pmask.to_bytes(2, "big")) + b"\x88\xb5"
                f = f.ljust(64, b"\0")
                for s, v in zip((0xa2, 0xa3, 0xa0), (0x78, 0x90, 1)):		# CPU_TX_CURR_PKT
                    sim.poke(f"s:{s:#x}", [v])
                at = 0x8000 | int.from_bytes(sim.peek("s:0xa6", 1) + sim.peek("s:0xa7", 1), "big") * 8
                sim.poke("x:0x100", bytes((0, 0, 0, 0, len(f), 0, 0, 0)) + f)
                for s, v in zip(range(0xb3, 0xb8), (0x00, 0x01, at & 0xff, at >> 8, 9)):
                    sim.poke(f"s:{s:#x}", [v])
                reg(0x7850, 1)		# NIC_TXCMD
                return leaves()
            for p in PORTS:
                sim.link(p)
            for r in {**SWITCH, **TRUNK, 0x7844: 0x7fd, 0x7860: 1}.items():		# the CPU port's TX area, and sending on
                reg(*r)
            sim.nic_capture()
            got = cpu_sends()
            check(got == [3, 4, 5, A, 8], f"the CPU's broadcast: out of port {A}, not {B} {got}")
            got = cpu_sends(1 << A | 1 << B)
            check(got == [A, B], f"the CPU's frame for ports {A} and {B}: out of both {got}")
            for r in KNOWN:
                reg(*r)
            got = cpu_sends(to=MAC)
            check(got == [A], f"the CPU's frame to an address known on port {A}: out of it {got}")
            sim.link(A, False)
            got = cpu_sends(), cpu_sends(to=MAC)
            check(got == ([3, 4, 5, B, 8], [B]), f"port {A}'s cable pulled: the broadcast takes port {B}, and so does the other {got}")
            sim.link(A)
            reg(STATES, 0xfffff & ~(3 << 2 * A) | 1 << 2 * A)
            got = cpu_sends(), cpu_sends(to=MAC)
            reg(STATES, 0xfffff)
            check(got == ([3, 4, 5, B, 8], [B]), f"port {A} blocked by spanning tree: the broadcast takes port {B}, and so does the other {got}")
            probe = b"\xff" * 6 + b"\x00\xe0\x4c\0\0\0" + b"\x88\x99\x23" + b"\x01\x02\x03\x04\x05\x06" + b"\0" * 39
            reg(0x106c, 1)		# loop detection takes it
            for port, want in ((P, [3, 5, A, 8]), (B, [3, 4, 5, 8])):
                sim.nic_inject(port, probe)
                got = leaves()
                check(got == want, f"another switch's loop probe, in on port {port}: out of ports {got}")
    print("test_trunk: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
