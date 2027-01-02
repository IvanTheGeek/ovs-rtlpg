#!/usr/bin/env python3
"""test_port_states.py - what a port does in each of spanning tree's states, without a firmware.

    tests/stp/test_port_states.py [--rtlsim build/rtlsim]

MSTP_STATES (0x5310) has two bits for each port: disabled, blocking, learning
or forwarding. The test sets the registers as a firmware does, one port in each
state in turn and the others forwarding, and follows frames through the flows
that rtlsim makes of them (tests/flows.py). An RTL8372, asked with broadcasts,
does the same:

- what comes in on the port goes on only if it is forwarding: a broadcast, a
  multicast, a frame to the CPU or to an address that is known elsewhere or
  nowhere. Of the other three states, a BPDU reaches the CPU in each
  (tests/rma/test_rma.py has more about those), and so does an IGMP report
  while IGMP is trapped, if the port would take it in when it is forwarding;
- nothing leaves by the port in those three: a broadcast goes to the other
  ports, and a frame to an address that is known at this one goes nowhere;
- the switch learns who sent what came in, in the frame's VLAN, if the port is
  forwarding or learning, and else not; nor where the port takes no frame with
  such a tag. From a known sender there is no copy for that anymore, and one
  that was known at another port is learned here;
- each port has a state of its own;
- a port that is learning does so with what else a firmware sets: as one of a
  trunk group, within what it may take in, with its frames copied to a mirror
  port, and with groups looked up by IP and IGMP trapped.

--control's nic inject teaches the L2 table on the same ports.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from flows import BOARD, CPU, LOOP, PORTS, SWITCH, compiled, follow, limits, sfrs, write_image
from rtlsim_ctl import Sim

P, Q = 4, 5			# physical: the port whose state changes, and another
STATES, INGRESS, VLAN_CTRL, VLAN_FILTER = 0x5310, 0x4e10, 0x4e14, 0x4e18
TRUNK, LIMIT_IN, MIRROR, COPIED, LOOKUP = 0x4f38, 0x4c18, 0x6048, 0x604c, 0x5350
SNOOP = {0x52a0 + 4 * p: 0x2a for p in PORTS}	# IGMP is trapped, as the firmware has it
NAMES = "disabled", "blocking", "learning", "forwarding"
STRANGER, AT_P, AT_Q, SWITCHS = "02:00:00:00:00:01", "02:00:00:00:0a:04", "02:00:00:00:0b:05", "02:00:00:00:0c:09"
ALL, BPDU, REPORT = "ff:ff:ff:ff:ff:ff", "01:80:c2:00:00:00", "01:00:5e:00:00:16"
IS_IGMP = {"dl_type": "0x0800", "nw_proto": "2"}
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def states(some):
    """The register with these ports' states, all others forwarding"""
    val = 0xfffff
    for p, s in some.items():
        val = val & ~(3 << 2 * p) | s << 2 * p
    return val


def entry(mac, port):
    """The writes for an address that is known at a port, in VLAN 1: the CPU's is static"""
    m = bytes.fromhex(mac.replace(":", ""))
    return [(0x5cb8, int.from_bytes(m[2:], "big")), (0x5cbc, (port & 3) << 30 | 1 << 29 | 1 << 16 | m[0] << 8 | m[1]),
            (0x5cc0, (port == CPU) << 16 | 7 << 2 | port >> 2), (0x5cac, 4 << 8 | 3)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-stp-") as d:
        image = os.path.join(d, "regs.bin")

        def switch(some, regs={}, more=()):
            """What its flows do with a frame, with three addresses known: where it goes, as a set if nobody gets it twice, and the VLANs in which its sender is learned"""
            flows = compiled(a.rtlsim, image, [*{**SWITCH, STATES: states(some), **regs}.items(),
                                               *entry(AT_P, P), *entry(AT_Q, Q), *entry(SWITCHS, CPU), *more])

            def way(port, dst, vid=None, src=STRANGER, **frame):
                got = follow(flows, port, dst, vid, src=src, **frame)
                to = [x for x in got if x[0] != "learn"]
                return set(to) if len(to) == len(set(to)) else to, [v for who, v in got if who == "learn"]
            way.flows = flows
            return way

        def everybody(but):
            return {("cpu", 1)} | {(p, None) for p in PORTS if p not in but}

        for s, name in enumerate(NAMES):
            way, opens, learns = switch({P: s}), s == 3, s >= 2
            want = {"a broadcast": (ALL, everybody([P])), "a multicast": ("01:00:5e:01:02:03", everybody([P])), "one to nobody known": ("02:00:00:00:00:99", everybody([P])),
                    "one to an address at another port": (AT_Q, {(Q, None)}), "one to the CPU": (SWITCHS, {("cpu", 1)})}
            got = {what: way(P, dst)[0] for what, (dst, _) in want.items()}
            wrong = [f"{what} goes to {sorted(got[what], key=str)}" for what, (_, to) in want.items() if got[what] != (to if opens else set())]
            check(not wrong, f"{name}: what comes in on the port goes {'where it should' if opens else 'nowhere'}: {', '.join(want)} {wrong or ''}")
            got = way(P, BPDU)[0]
            check(got == (everybody([P]) if opens else {("cpu", None)}), f"{name}: a BPDU from there goes to {'all' if opens else 'the CPU alone'} {sorted(got, key=str)}")
            got = [way(P, REPORT, **IS_IGMP) for way in (switch({P: s}, SNOOP), way)]
            sender = [1] if learns else []
            check(got == [({("cpu", None)}, sender), (everybody([P]) if opens else set(), sender)],
                  f"{name}: an IGMP report from there goes to the CPU alone, as it came in, while IGMP is trapped, and else {'to all' if opens else 'nowhere'} {got}")
            got = [[switch({P: s}, {**SNOOP, **regs})(P, REPORT, vid, **IS_IGMP) for vid in vids] for regs, vids in
                   (({}, (0, 1, 2)), ({INGRESS: 1 << 2 * P}, (None, 1)), ({INGRESS: 2 << 2 * P}, (None, 1)), ({VLAN_CTRL: 4, VLAN_FILTER: 0x1f8}, (None, 1, 2)))]
            bare, one, no = ({("cpu", None)}, sender), ({("cpu", 1)}, sender), (set(), [])
            check(got == [[one, one, ({("cpu", 2)}, [2] if learns else [])], [no, one], [bare, no], [bare, one, no]],
                  f"{name}: with a tag it goes there, too, in the tag's VLAN; but not if the port takes no frame with such a tag, or none without, or isn't in the VLAN {got}")
            got = way(Q, ALL)[0], way(Q, AT_P)[0]
            check(got == ((everybody([Q]), {(P, None)}) if opens else (everybody([P, Q]), set())),
                  f"{name}: a broadcast from another port {'leaves by this one too' if opens else 'goes to the others'}, "
                  f"a frame to an address that is known here {'by this one alone' if opens else 'nowhere'} {[sorted(x, key=str) for x in got]}")
            got = {what: [way(P, dst, vid)[1] for vid in (None, 0, 1, 2)] for what, (dst, _) in {**want, "a BPDU": (BPDU, 0)}.items()}
            check(all(x == ([[1], [1], [1], [2]] if learns else [[]] * 4) for x in got.values()),
                  f"{name}: the sender is {'learned, in VLAN 1 without a tag and with a priority tag, else in the VLAN of the tag' if learns else 'not learned'}"
                  f"{'' if all(x == got['a broadcast'] for x in got.values()) else ' everywhere'} {got['a broadcast']}")
            got = way(P, ALL, src=AT_P)[1], way(P, ALL, src=AT_Q)[1]
            check(got == ([], [1] if learns else []),
                  f"{name}: not once more if it is known here{', but if it was known at another port' if learns else ', nor if it is known at another port'} {got}")

        way = switch({P: 0}, SNOOP)
        got = way(P, ALL)[0], way(P, REPORT)[0], way(P, REPORT, dl_type="0x0800", nw_proto="17")[0], way(P, BPDU)[0], way(Q, REPORT, **IS_IGMP)[0]
        check(got == (set(), set(), set(), {("cpu", None)}, {("cpu", None)}), f"IGMP trapped and the port closed: nothing else reaches the CPU from there than IGMP and BPDUs, and from another port IGMP does {got}")
        got = [switch({P: 2}, {INGRESS: 1 << 2 * P})(P, ALL, vid)[1] for vid in (None, 0, 1)] + [switch({P: 2}, {INGRESS: 1 << 2 * P, **SNOOP})(P, REPORT, 0, **IS_IGMP)] + [switch({P: 2}, {VLAN_CTRL: 4, VLAN_FILTER: 0x1f8})(P, ALL, vid)[1] for vid in (1, 2)]
        check(got == [[], [], [1], (set(), []), [1], []], f"learning: not without a tag, or with a priority tag, where the port takes tagged frames only, nor in a VLAN that it isn't in {got}")

        some = dict(zip(PORTS, (2, 0, 3, 1, 2, 3)))
        way, open_ = switch(some), [p for p, s in some.items() if s == 3]
        got = {p: way(p, ALL) for p in PORTS}
        want = {p: ({("cpu", 1)} | {(q, None) for q in open_ if q != p} if s == 3 else set(), [1] if s >= 2 else []) for p, s in some.items()}
        check(got == want, f"six ports in different states: a broadcast from each goes from the forwarding to the forwarding ones, "
                           f"and is learned at those and the learning ones {'' if got == want else got}")
        got = {p: (switch({p: 2})(p, ALL), sorted(who for who, _ in switch({p: 2})(p % 6 + 3, ALL)[0] if who != "cpu")) for p in PORTS}
        want = {p: ((set(), [1]), [q for q in PORTS if q not in (p, p % 6 + 3)]) for p in PORTS}
        check(got == want, f"each of the ports in turn is learning: it learns, and the others go on without it {'' if got == want else got}")

        way = switch({P: 2, Q: 2}, {TRUNK: 1 << P | 1 << Q})
        got = [way(p, ALL, src=src) for p in (P, Q) for src in (STRANGER, AT_P, AT_Q)], way(3, ALL)[0]
        check(got == ([(set(), [1]), (set(), []), (set(), [])] * 2, everybody([3, P, Q])),
              f"a trunk group that is learning: what comes in on either port goes nowhere, and is learned unless it is known on one of the two; nothing leaves there {got}")
        got = limits(switch({P: 2}, {LIMIT_IN + 4 * P: 1 << 20 | 64}).flows, P, ALL)
        check(got == {"learn": [101 + P]}, f"a port that is learning and has a limit on what it takes in: that comes first, once, and then the switch learns {got}")
        got = switch({P: 2}, {MIRROR: 8 << 1 | 1, COPIED: 1 << 16 + P})(P, ALL)
        check(got == ({(8, None)}, [1]), f"one that is copied to a mirror port: that gets what came in, once, and nobody else does {got}")
        group = sum(1 << p for p in (Q, 7))
        way = switch({P: 2}, {LOOKUP: 8, **SNOOP}, [(0x5cb8, 0), (0x5cbc, (group & 3) << 30 | 0x1f010203), (0x5cc0, group >> 2), (0x5cac, 4 << 8 | 3)])
        got = [way(p, "01:00:5e:01:02:03", ip="239.1.2.3") for p in (P, 3)] + [way(p, REPORT, **IS_IGMP) for p in (P, 3)]
        check(got == [(set(), [1]), ({(Q, None), (7, None)}, [1])] + [({("cpu", None)}, [1])] * 2,
              f"a stream to a group in the table: from a port that is learning nowhere, but the switch learns; from another to the group. An IGMP report from either to the CPU {got}")
        regs = {**SNOOP, LIMIT_IN + 4 * P: 1 << 20 | 64, MIRROR: 8 << 1 | 1, COPIED: 1 << 16 + P}
        got = [limits(switch({P: s}, regs).flows, P, REPORT, **IS_IGMP) for s in range(4)]
        check(got == [{to: [101 + P] for to in ("cpu", 8, *(["learn"] if s >= 2 else []))} for s in range(4)],
              f"an IGMP report from a closed port, too, passes the limit on what the port takes in, once, and then the mirror port gets its copy {got}")

        write_image(image, {}, LOOP)
        with Sim(image, board=BOARD, rtlsim=a.rtlsim, args=["--quiet"]) as sim:
            def reg(addr, val):
                for s, v in sfrs(addr, val):
                    sim.poke(f"s:{s:#x}", [v])
            for r in SWITCH.items():
                reg(*r)
            want, wrong, n = {}, [], 0
            for p in range(9):
                sim.link(p)
                reg(0x50c0 + 4 * p, 0x3f8)		# isolation: it may send to the CPU
                for s in range(4):
                    reg(STATES, states({p: s}))
                    for tag, vid in (b"", 1), (b"\x81\x00\x00\x07", 7), (b"\x81\x00\x60\x00", 1):	# the last has a priority alone
                        n += 1
                        taken = sim.nic_inject(p, b"\xff" * 6 + bytes((2, 0, 0, 0, 0xaa, n)) + tag + b"\x88\xb5" + bytes(46))
                        if s >= 2:
                            want[n] = p, vid
                        if taken != (s == 3 and vid == 1):
                            wrong.append((p, NAMES[s], tag.hex()))
            rows = [[int(w, 16) for w in l.split()] for l in sim.block("table dump l2")]
            got = {x & 0xff: (y >> 30 | (z & 3) << 2, y >> 16 & 0xfff) for _, x, y, z in rows}
            check(got == want, f"--control: of {n} senders, on each port in each state, without a tag, with one and with a priority tag, the table has the {len(want)} from a learning or forwarding port "
                               f"{sorted(set(want.items()) ^ set(got.items())) or ''}")
            check(not wrong, f"and the CPU gets what comes in on a forwarding port, unless it is for a VLAN without the CPU {wrong or ''}")
    print("test_port_states: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
