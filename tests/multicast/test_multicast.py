#!/usr/bin/env python3
"""test_multicast.py - where an IP multicast stream goes (src/fabric/compiler.cpp), without a firmware.

    tests/multicast/test_multicast.py [--rtlsim build/rtlsim]

The test sets the chip up through its registers and follows a stream that
comes in on one port through the flows that rtlsim makes of them
(tests/flows.py). By RTLPlayground's doc/igmp.md, and what was measured on a
switch (compiler.cpp):

- a group that isn't in the table goes to every port, nowhere, or to the CPU
  alone, as a register says for the port it comes in on; 224.0.0.x always goes
  to every port;
- a group in the table goes to its members alone, by its IP address while the
  chip looks that up, by its MAC address and VLAN while it doesn't;
- an entry for one sender of a group is in the table, and forwards nothing.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from flows import PORTS, SWITCH, compiled, follow

P, Q, R = 4, 5, 6		# physical: the port the streams come in on, and two members
GROUP, SENDER = "239.1.2.3", "192.168.1.7"
L2_CTRL, IP_LOOKUP = 0x5350, 1 << 3		# RTLPlayground's L2_CTRL_LUT_IPMC_HASH
MISS, FLOOD, DROP, TRAP = 0x4f78, 0, 1, 2	# IPV4_PORT_MC_LM_ACT: 2 bits a port
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def octets(ip):
    return [int(x) for x in ip.split(".")]


def write(a, b, c):
    """An entry into the address table"""
    return [(0x5cb0, 0), (0x5cb8, a), (0x5cbc, b), (0x5cc0, c), (0x5cac, 4 << 8 | 3)]


def by_ip(group, ports, sender="0.0.0.0"):
    g, mask = octets(group), sum(1 << p for p in ports)
    return write(int.from_bytes(bytes(octets(sender)), "big"), (mask & 3) << 30 | 1 << 28 | (g[0] & 15) << 24 | g[1] << 16 | g[2] << 8 | g[3], mask >> 2)


def by_mac(group, ports, vid=1):
    g, mask = octets(group), sum(1 << p for p in ports)
    return write(0x5e << 24 | (g[1] & 0x7f) << 16 | g[2] << 8 | g[3], (mask & 3) << 30 | 1 << 29 | vid << 16 | 0x0100, mask >> 2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-mc-") as d:
        def goes(*entries, miss=FLOOD, lookup=True, group=GROUP, port=P):
            """The ports that a stream gets to, the CPU's among them"""
            regs = [*SWITCH.items(), *(r for e in entries for r in e), (L2_CTRL, IP_LOOKUP * lookup), (MISS, miss << 2 * P)]
            g = octets(group)
            got = follow(compiled(a.rtlsim, os.path.join(d, "regs.bin"), regs), port, f"01:00:5e:{g[1] & 0x7f:02x}:{g[2]:02x}:{g[3]:02x}", ip=group)
            return {who for who, _ in got if who != "learn"}
        others = {"cpu"} | {p for p in PORTS if p != P}
        check(goes() == others, "a group that isn't in the table: to every other port")
        check(goes(miss=DROP) == set(), "with the register at drop: nowhere")
        check(goes(miss=TRAP) == {"cpu"}, "at trap: to the CPU alone")
        got = [goes(miss=m, group="224.0.0.251") for m in (DROP, TRAP)]
        check(got == [others, others], "224.0.0.251: to every other port all the same")
        check(goes(miss=DROP, port=Q) == {"cpu"} | {p for p in PORTS if p != Q}, "from a port whose bits are at flood: to every other port")

        known = by_ip(GROUP, (Q, R))
        got = [goes(known, miss=m) for m in (FLOOD, DROP, TRAP)]
        check(got == [{Q, R}] * 3, f"in the table: to its members alone, whatever the register says {got}")
        check(goes(known, miss=DROP, group="239.1.2.4") == set(), "another group: nowhere")
        check(goes(known, lookup=False) == others, "while the chip doesn't look IP addresses up: to every other port")
        one = by_ip(GROUP, (R,), SENDER)
        check(goes(one, miss=DROP) == set(), "an entry for one sender of the group: it forwards nothing")
        check(goes(by_ip(GROUP, (Q,)), one) == {Q}, "beside the group's own: to that one's members")

        check(goes(by_mac(GROUP, (Q,)), lookup=False) == {Q}, "in the table by its MAC address, without the IP lookup: to its members alone")
        check(goes(by_mac(GROUP, (Q,), vid=5), lookup=False) == others, "for a VLAN that isn't there: to every other port")
        check(goes(by_mac(GROUP, (Q,)), miss=DROP) == set(), "with the IP lookup: that entry isn't looked at")
    print("test_multicast: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
