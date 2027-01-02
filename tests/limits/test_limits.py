#!/usr/bin/env python3
"""test_limits.py - what a port takes in and sends out at most, and storm control (src/fabric/limits.h), without a firmware.

    tests/limits/test_limits.py [--rtlsim build/rtlsim]

The test sets the registers as a firmware does. It looks at the meters that
rtlsim makes of them, and at which of them a frame passes (tests/flows.py):

- a port's limit on what it takes in is passed by all that comes in there, but
  for the kinds of frames that a register names, and for the CPU's copy of a
  frame that is trapped;
- one on what it sends out by the frames that leave there, each port's on its
  own, a trunk group's port among them;
- how much either lets through at once goes by the rate, and for what comes in
  also by whether the port drops the rest or has the sender wait;
- a storm limit by the kind of frames that it is for, and by no other;
- a meter's rate and burst are the register's, in frames or in kbit.

With --ofp, and the test standing in for Open vSwitch (tests/ofp), a meter is
there before a flow names it, changes without the flows, and goes when none
names it anymore; and all are there after a new connection, too.
"""
import argparse, os, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), os.path.join(HERE, "../ofp")]
from flows import BOARD, LOOP, PORTS, SWITCH, compiled, limits, sfrs, write_image
from test_ofp import FLOW_MOD, METER_ADD, METER_DELETE, METER_MOD, METER_MODIFY, connect

P, Q, R, FAR = 4, 5, 6, 8	# physical. FAR has its storm meters in the kind's second register
ON = 1 << 20			# a port's own limit: beside the rate, in steps of 16 kbit/s
PASS, IN, WAIT, OUT = 0x4c10, 0x4c18, 0x4c8c, 0x1c34	# RTLPlayground's RTL837X_IGBW_CTRL, IGBW_PORT_CTRL, IGBW_PORT_FC_CTRL, EGBW_PORT_CTRL
VLAN_CTRL, FILTER, TRUNK, LOOKUP, MISS = 0x4e14, 0x4e18, 0x4f38, 0x5350, 0x4f78
STORM, METER_OF, RATE, BURST, FRAMES = 0x54e4, 0x54f4, 0x5cf0, 0x5df0, 0x5ef0
BROADCASTS, GROUP, UNICASTS, MULTICASTS = range(4)	# the kinds, by number
ALL, MAC, HOST = "ff:ff:ff:ff:ff:ff", "01:00:5e:01:02:03", "02:00:00:00:00:aa"
# the L2 table's entries for HOST on port Q, and for the group 239.1.2.3 on ports Q and R, by its IP and by its MAC
KNOWN = [(0x5cb8, 0x000000aa), (0x5cbc, (Q & 3) << 30 | 1 << 29 | 1 << 16 | 0x0200), (0x5cc0, 7 << 2 | Q >> 2), (0x5cac, 4 << 8 | 3)]
BY_IP = [(0x5cb8, 0), (0x5cbc, ((1 << Q | 1 << R) & 3) << 30 | 0x1f010203), (0x5cc0, (1 << Q | 1 << R) >> 2), (0x5cac, 4 << 8 | 3), (LOOKUP, 8)]
BY_MAC = [(0x5cb8, 0x5e010203), (0x5cbc, ((1 << Q | 1 << R) & 3) << 30 | 1 << 29 | 1 << 16 | 0x0100), *BY_IP[2:4]]
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def storm(kind, port, meter, rate, burst=0x2000, frames=False):
    """Storm control as a firmware sets it: the port's bit, its meter, and that"""
    return [(METER_OF + 8 * kind + 4 * (port // 5), meter << 6 * (port % 5)), (RATE + 4 * meter, rate), (BURST + 4 * meter, burst),
            (FRAMES + 4 * (meter // 32), frames << meter % 32), (STORM + 4 * kind, 1 << port)]


def on_the_wire(rtlsim, d):
    """The meters as the switch gets them, while a firmware changes one register after the other, here at each character on its UART"""
    KBPS, PPS, DROP = 1 | 4, 2 | 4, (1, 16)		# with a burst; a band and its length
    A, B, C = 24, 25, 40		# the chip's meters: broadcasts pass A, later B, unknown multicast C. OVS's numbers are 1 higher
    first = [*SWITCH.items(), (PASS, 0), (IN + 4 * P, ON | 64), *storm(BROADCASTS, P, A, 100, 100, True), *storm(MULTICASTS, P, C, 500), (RATE + 4 * B, 50)]	# B's burst: a reset leaves 8 KB
    meters = {105: (KBPS, *DROP, 1024, 525), A + 1: (PPS, *DROP, 100, 100), C + 1: (KBPS, *DROP, 500, 66)}
    MODIFY, ADD, DELETE = (METER_MOD, METER_MODIFY), (METER_MOD, METER_ADD), (METER_MOD, METER_DELETE)
    FLOW = FLOW_MOD, 0
    steps = [("what a port takes in: the meter changes, and no flow", (IN + 4 * P, ON | 640), {105: (KBPS, *DROP, 10240, 525)}, [MODIFY]),
             ("that it has the sender wait, and doesn't drop the rest", (WAIT, 1 << P), {105: (KBPS, *DROP, 10240, 2560)}, [MODIFY]),
             ("a storm meter's rate", (RATE + 4 * A, 200), {A + 1: (PPS, *DROP, 200, 100)}, [MODIFY]),
             ("its burst", (BURST + 4 * A, 300), {A + 1: (PPS, *DROP, 200, 300)}, [MODIFY]),
             ("its unit", (FRAMES, 0), {A + 1: (KBPS, *DROP, 200, 3)}, [MODIFY]),
             ("which one the port is given", (METER_OF + 8 * BROADCASTS, B << 6 * P), {A + 1: None, B + 1: (KBPS, *DROP, 50, 66)}, [ADD, FLOW, DELETE]),
             ("what comes in whatever the rate: a flow more", (PASS, 0x10), {}, [FLOW]),
             ("what a port sends out", (OUT + 0x400 * Q, ON | 625), {206: (KBPS, *DROP, 10000, 2500)}, None),
             ("no storm limit on broadcasts: its meter goes, but the flow that keeps them out of the other's stays", (STORM + 4 * BROADCASTS, 0), {B + 1: None}, [FLOW, DELETE]),
             ("a new connection to a switch that still has them: all there again", None, {}, None),
             ("no limits at all", (IN + 4 * P, 64), {105: None}, None), ("", (STORM + 4 * MULTICASTS, 0), {C + 1: None}, None), ("", (OUT + 0x400 * Q, 0), {206: None}, None)]
    image, path = os.path.join(d, "steps.bin"), os.path.join(d, "ofp.sock")
    write_image(image, [], bytes((0x75, 0x98, 0x50)) + b"".join(	# mov SCON,#0x50: the UART receives
        b"".join(bytes((0x75, s, v)) for r in regs for s, v in sfrs(*r)) + bytes.fromhex("3098fd c298")	# jnb RI,.; clr RI
        for regs in [first, *([s[1]] for s in steps if s[1])]) + LOOP)
    p = subprocess.Popen([rtlsim, "--image", image, "--board", BOARD, "--ofp", path, "--cycles", "0", "--quiet"], stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0)
    try:
        sw = connect(path)

        def comes(got=None):
            """Within 5 s, the switch has these meters and no others, by these messages, and each has a flow that names it"""
            end = time.monotonic() + 5
            while time.monotonic() < end:
                sw.sync()
                if sw.meters == meters and (sw.got or got is None):
                    sw.sync()		# and the flows that come with them
                    return not sw.refused and {m for f, m in sw.names.items() if f in sw.flows and m} == set(meters) and got in (None, sw.got)
            return False

        check(comes(), f"on the wire: each meter, and then the flows that name it {sw.meters} {sw.refused}")
        for name, write, change, got in steps:
            sw.got.clear()
            meters = {m: x for m, x in {**meters, **change}.items() if x}
            if write:
                p.stdin.write(b"x")
            else:
                sw.sock.close()
                sw = connect(path, sw.flows, sw.meters)
            ok = comes(got)
            if name or not ok or not meters:
                check(ok, f"... {name or 'the last one off: no meter is left'} {sw.meters} {sw.got if got else ''} {sw.refused or ''}")
        check(not any(f[0] > 3 for f in sw.flows), f"and no flow of theirs, either {len(sw.flows)}")
    finally:
        p.kill()
        p.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-limits-") as d:
        def switch(*regs):
            """The flows and meters for these registers"""
            meters = {}
            flows = compiled(a.rtlsim, os.path.join(d, "regs.bin"), [*SWITCH.items(), *regs], meters)
            return flows, {int(k): v for k, v in meters.items()}

        def passes(flows, port, dst=ALL, **frame):
            """The meters that all copies of a frame pass; what the chip learns from isn't one"""
            got = {tuple(m) for who, m in limits(flows, port, dst, **frame).items() if who != "learn"}
            return list(got.pop()) if len(got) == 1 else got

        flows, meters = switch((PASS, 0x3f))
        check(not meters and max(f[0] for f in flows) == 3 and not any("resubmit" in a and a != "resubmit(,0)" for f in flows for a in f[3]),
              "no limit set: no meter, no table for any, and no flow that looks there")

        # what a port takes in
        flows, meters = switch((IN + 4 * P, ON | 64), (PASS, 0))
        check(meters == {105: "kbps burst bands=type=drop rate=1024 burst_size=525"}, f"port {P} takes in 64 steps of 16 kbit/s {meters}")
        got = [passes(flows, P, vid=v) for v in (None, 0, 1)] + [passes(flows, P, HOST), passes(flows, Q)]
        check(got == [[105]] * 4 + [[]], f"its frames pass that, without a tag, with VID 0 and with 1, but port {Q}'s don't {got}")
        filtering = (VLAN_CTRL, 4), (FILTER, 0x3ff)
        got = passes(switch((IN + 4 * P, ON | 64), (PASS, 0), *filtering)[0], P, vid=1)
        check(got == [105], f"nor does one with a tag get around it when the port filters VLANs {got}")
        got = [switch((IN + 4 * p, ON | r))[1].get(101 + p) for p, r in ((3, 0), (FAR, 0xfffff))]
        check(got == ["kbps burst bands=type=drop rate=1 burst_size=525", "kbps burst bands=type=drop rate=16777200 burst_size=83886"],
              f"a rate of 0, which Open vSwitch can't take, and the highest {got}")

        def at_once(limit, waits):
            """How much a port's limit lets through at once, in kbit, by the steps of its rate: from 16 kbit/s to 1 Gbit/s"""
            return [int(meter.split("=")[-1]) for r in (1, 64, 640, 6400, 6600, 62500) for meter in switch((limit, ON | r), (WAIT, waits))[1].values()]
        got = at_once(IN + 4 * P, 0x3ff & ~(1 << P))
        check(got == [525] * 4 + [528, 5000], f"a port that drops what is over its limit: 64 KB get in at once, as on a switch, but 5 ms at the rate or more, with which Open vSwitch can hold it {got}")
        got = at_once(IN + 4 * P, 1 << P)
        check(got == [525, 525, 2560, 25600, 26400, 250000], f"one that has the sender wait, which can't be had here: a quarter of a second at the rate, for TCP to get it {got}")
        got = at_once(OUT + 0x400 * P, 0), at_once(OUT + 0x400 * P, 0x3ff)
        check(got == ([525, 525, 2560, 25600, 26400, 250000],) * 2, f"what it sends out would wait, too, whatever it does with what comes in {got[0]}")
        kinds = {"IGMP": dict(dl_type="0x0800", nw_proto="2"), "Realtek's own": dict(dl_type="0x8899"), "BPDU": dict(dst="01:80:c2:00:00:00"),
                 "LLDP": dict(dst="01:80:c2:00:00:0e"), "ARP request": dict(dl_type="0x0806", arp_op="1"),
                 "ARP reply": dict(dl_type="0x0806", arp_op="2"), "to a DHCP server": dict(ip="255.255.255.255", tp_dst="67"),
                 "to a DHCP client": dict(ip="255.255.255.255", tp_dst="68"), "other UDP": dict(ip="255.255.255.255", tp_dst="69"),
                 "to 01:80:c2:00:00:10": dict(dst="01:80:c2:00:00:10")}
        for bit, free in ((0x01, ["IGMP"]), (0x02, ["Realtek's own"]), (0x04, ["BPDU"]), (0x08, ["BPDU", "LLDP"]), (0x10, ["ARP request"]),
                          (0x20, ["to a DHCP server", "to a DHCP client"])):
            flows, _ = switch((IN + 4 * P, ON | 64), (PASS, bit))
            got = [k for k, frame in kinds.items() if passes(flows, P, **frame) == []]
            check(got == free, f"what isn't limited with bit {bit:#04x} of the register: {', '.join(got)}")
        trap = [(0x4ecc, 0x10), (0x4ed4, 0x20), (0x6724, 9)]		# BPDUs to the CPU, LACP frames dropped
        got = [[limits(switch((IN + 4 * P, ON | 64), (PASS, bits), *trap)[0], P, f"01:80:c2:00:00:0{n}") for n in (0, 2)] for bits in (0, 0x3f)]
        check(got == [[{"cpu": [], "learn": [105]}, {"learn": [105]}], [{"cpu": [], "learn": []}, {"learn": []}]],
              f"a trapped BPDU, a dropped LACP frame: what they are learned from is limited unless the register names them, the CPU's copy never {got}")

        # what a port sends out
        flows, meters = switch((OUT + 0x400 * Q, ON | 625), (OUT + 0x400 * FAR, ON | 1), *KNOWN)
        check(meters == {206: "kbps burst bands=type=drop rate=10000 burst_size=2500", 209: "kbps burst bands=type=drop rate=16 burst_size=525"},
              f"ports {Q} and {FAR} send out 10,000 and 16 kbit/s {meters}")
        got = {who: m for who, m in limits(flows, P, ALL).items() if m}
        check(got == {Q: [206], FAR: [209]}, f"of a broadcast, their copies pass that, each its own {got}")
        got = limits(flows, P, HOST), limits(flows, Q, ALL).get(FAR)
        check(got == ({"learn": [], Q: [206]}, [209]), f"and so does a frame to an address known on port {Q}, and one that comes in there {got}")
        flows, _ = switch((OUT + 0x400 * Q, ON | 625), (TRUNK, 1 << Q | 1 << R), (TRUNK + 4, 1 << 3 | 1 << FAR))
        got = [f[2:] for f in flows if f[0] == 8]
        check(got == [([["metadata", f"{Q + 1 << 16:#x}/0xffff0000"]], [f"clone(resubmit({Q + 1},7),output(port={Q + 1},max_len=65535))"]),
                      ([["metadata", f"{R + 1 << 16:#x}/0xffff0000"]], [f"output:{R + 1}"])],
              f"a trunk group of ports {Q} and {R}: the frame passes port {Q}'s when it goes out there {got}")
        flood = next(f[3] for f in flows if f[0] == 3 and f"metadata" in dict(f[2]) and dict(f[2])["metadata"].startswith("0x3f8"))
        members = "symmetric_l4,0,hrw,ofport"
        check(f"bundle_load({members},OXM_OF_METADATA[16..31],members:{Q + 1},{R + 1})" in flood and "resubmit(,8)" in flood
              and f"bundle({members},members:4,{FAR + 1})" in flood, f"and a group without a limit is as it was {flood}")

        # storm control
        frames = {"a broadcast": dict(dst=ALL), "a multicast": dict(dst=MAC, ip="239.1.2.3"), "one that isn't IP": dict(dst="01:00:00:00:00:77"),
                  "a unicast": dict(dst="02:00:00:00:00:bb"), "a known unicast": dict(dst=HOST)}
        for kind, name, want in ((BROADCASTS, "broadcasts", ["a broadcast"]), (GROUP, "known groups", []), (UNICASTS, "unknown unicast", ["a unicast"]),
                                 (MULTICASTS, "unknown multicast", ["a multicast", "one that isn't IP"])):
            flows, meters = switch(*storm(kind, P, 24 + 4 * P + kind, 100, 100, True), *KNOWN)
            m = 25 + 4 * P + kind
            got = {n: passes(flows, P, **f) for n, f in frames.items()}
            check(meters.get(m) == "pktps burst bands=type=drop rate=100 burst_size=100" and got == {n: [m] * (n in want) for n in frames},
                  f"a limit on {name}: passed by {', '.join(n for n in got if got[n]) or 'nothing here'}, and by no other")
            got = passes(flows, Q, **frames[want[0]]) if want else []
            check(got == [], f"... nor by what comes in on port {Q} {got}")
        for name, entry in (("IP", BY_IP), ("MAC", BY_MAC)):
            got = [passes(switch(*storm(k, P, 24, 100), *entry)[0], P, MAC, ip="239.1.2.3") for k in (GROUP, MULTICASTS)]
            check(got == [[25], []], f"a group in the table by its {name}: its frames pass the limit on known groups, not the other {got}")
        got = [passes(switch(*storm(MULTICASTS, P, 24, 100), (MISS, 1 << 2 * P))[0], P, f"01:00:5e:00:00:{n:02x}", ip=f"224.0.0.{n}") for n in (5, 251)]
        check(got == [[25], [25]], f"224.0.0.x, which goes out where other groups don't: the limit on unknown ones {got}")

        flows, meters = switch(*storm(BROADCASTS, FAR, 63, 1000), (IN + 4 * FAR, ON | 64), (PASS, 0), (OUT + 0x400 * P, ON | 1))
        check(meters.get(64) == "kbps burst bands=type=drop rate=1000 burst_size=66", f"in kbit/s, a burst of 8,192 bytes is 66 kbit {meters.get(64)}")
        got = limits(flows, FAR, ALL)
        check(got == {"learn": [109], "cpu": [109, 64], P: [109, 64, 205], **{p: [109, 64] for p in PORTS if p not in (P, FAR)}},
              f"with limits all along its way, a frame passes port {FAR}'s, the storm's, and where it goes out port {P}'s {got}")
        got = switch(*storm(BROADCASTS, P, 5, 0, 0))[1], switch(*storm(BROADCASTS, P, 5, 0, 0, True))[1]
        check(got == ({6: "kbps burst bands=type=drop rate=1 burst_size=1"}, {6: "pktps burst bands=type=drop rate=1 burst_size=1"}),
              f"a rate and a burst of 0, which Open vSwitch takes otherwise: 1 {got}")
        got = switch(*storm(BROADCASTS, P, 5, 819200))[1][6], switch(*storm(BROADCASTS, P, 5, 6700))[1][6], switch(*storm(BROADCASTS, P, 5, 65535, 64, True))[1][6]
        check([g.split()[-1] for g in got] == ["burst_size=8192", "burst_size=67", "burst_size=655"],
              f"a burst that is less than 10 ms at the rate, with which an Open vSwitch meter runs dry: as much as that {got}")
        flows, meters = switch(*storm(BROADCASTS, P, 9, 100), (METER_OF + 8 * UNICASTS + 4, 9 << 6 * (FAR % 5)), (STORM + 4 * UNICASTS, 1 << FAR))
        got = passes(flows, P), passes(flows, FAR, "02:00:00:00:00:bb"), list(meters)
        check(got == ([10], [10], [10]), f"a meter that two ports are given, for one kind and another: they share it {got}")
        on_the_wire(a.rtlsim, d)
    print("test_limits: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
