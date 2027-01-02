#!/usr/bin/env python3
"""test_intake.py - what the CPU gets of a frame that comes in past Open vSwitch, and whom the switch learns (src/sys/intake.h).

    tests/chip/test_intake.py [--rtlsim build/rtlsim]

nic inject and --nic have no Open vSwitch, whose flows decide that for all others. So
they have to come to what the flows say. The test sets a switch up at random, a few
dozen times over: each port's state, accepted frame types, VLANs and isolation, what the
chip traps or drops, which addresses and multicast groups it knows. Then it hands in
frames of all kinds on all ports, and compares for each:

- whether the CPU gets it, from which port, and with which VLAN tag, as a firmware fetches
  it from the ring, with what the flows say for it (tests/flows.py);
- the address table with the senders that the flows have learned, and in which VLAN.

The flows can't say what becomes of a loop probe, nor of a frame that is too short for a
cable or whose sender is a group, so those are looked at by themselves. That --nic has
the same rules is in tests/nic/test_cable.py.
"""
import argparse, collections, ipaddress, os, random, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from flows import BOARD, CPU, LOOP, PORTS, SWITCH, compiled, follow, sfrs, write_image
from rtlsim_ctl import Sim

SETUPS, FRAMES = 48, 80			# the ring has room for so many
STATES, TYPES, VLAN_CTRL, VLAN_FILTER, PVID, ISOLATION, IGMP_PORT, UNKNOWN_MC, L2_CTRL, RLDP = 0x5310, 0x4e10, 0x4e14, 0x4e18, 0x4e1c, 0x50c0, 0x52a0, 0x4f78, 0x5350, 0x106c
BPDU, LACP, LLDP, TRAP_TO = 0x4ecc, 0x4ed4, 0x4ee8, 0x6724
ALL, SWITCHS = "ff:ff:ff:ff:ff:ff", "02:00:00:00:10:09"
KNOWN = {p: f"02:00:00:00:10:0{p}" for p in (0, *PORTS)}		# a computer at each port, and at one that the board doesn't have
GROUPS = {"224.1.2.3": "01:00:5e:01:02:03", "239.5.6.7": "01:00:5e:05:06:07", "224.0.0.251": "01:00:5e:00:00:fb"}
GONE = "239.9.9.9", "01:00:5e:09:09:09"
ONE, TWO, WITHOUT, NONE = 1, 2, 0x303, 0x505		# VLANs: with all ports, with some, with some but not the CPU, and one that there isn't
# what a frame is for, its type and what follows, and how follow() is told of it
IPV4 = lambda proto, to: bytes.fromhex("45000020000000004000") [:9] + bytes((proto, 0, 0, 10, 0, 0, 1)) + bytes(map(int, to.split("."))) + bytes(12)
UDP, IGMP = 17, 2
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def mac(text):
    return bytes.fromhex(text.replace(":", ""))


def vlan(vid, members, untagged):
    return (0x5cb8, 1 << 25 | untagged << 10 | members), (0x5cac, vid << 16 | 3 << 8 | 3)


def entry(key, c, clear=0):
    """An entry of the address table, by the key in its first two words: written, or deleted"""
    return (0x5cb0, clear << 18), (0x5cb8, key & 0xffffffff), (0x5cbc, key >> 32), (0x5cc0, c), (0x5cac, 4 << 8 | 3)


def unicast(m, vid, port, static=False):
    return entry(((port & 3) << 30 | 1 << 29 | vid << 16) << 32 | int.from_bytes(mac(m), "big"), static << 16 | 7 << 2 | port >> 2)


def group_by_mac(m, vid, members, **how):
    return entry(((members & 3) << 30 | 1 << 29 | vid << 16) << 32 | int.from_bytes(mac(m), "big"), 1 << 16 | members >> 2, **how)


def group_by_ip(ip, members, source=0, **how):
    return entry(((members & 3) << 30 | 1 << 28 | int.from_bytes(bytes(map(int, ip.split("."))), "big") & 0xfffffff) << 32 | source, members >> 2, **how)


def setup(r):
    """The registers of a switch, at random, as pairs in the order in which they are written"""
    def members(cpu):
        return sum(1 << p for p in PORTS if r.random() < 0.7) | cpu << CPU
    regs = [*SWITCH.items(), *vlan(TWO, members(1), 0), *vlan(WITHOUT, members(0), 0x1f8)]
    regs += [(STATES, sum(r.choice((3, 3, 3, 0, 1, 2)) << 2 * p for p in PORTS) | 3 << 2 * CPU), (TYPES, sum(r.choice((0, 0, 0, 1, 2, 3)) << 2 * p for p in PORTS))]
    regs += [(VLAN_CTRL, r.choice((0, 3, 4, 7))), (VLAN_FILTER, r.choice((0x3f8, members(1))))]
    pvid = lambda: r.choice((ONE, ONE, TWO, WITHOUT, NONE))
    regs += [(PVID + 4 * i, pvid() | pvid() << 12) for i in range(5)]
    regs += [(ISOLATION + 4 * p, members(r.random() < 0.8)) for p in PORTS]
    regs += [(a, r.choice((0x00, 0x10, 0x20))) for a in (BPDU, LACP, LLDP)] + [(TRAP_TO, r.choice((CPU, CPU, 0xf)))]
    trap = r.choice((0x15, 0x2a))
    regs += [(IGMP_PORT + 4 * p, trap) for p in range(10)]
    regs += [(UNKNOWN_MC, sum(r.randrange(4) << 2 * p for p in PORTS)), (L2_CTRL, r.choice((0, 8)))]
    for v in ONE, TWO, WITHOUT:
        regs += [x for p, m in KNOWN.items() if r.random() < 0.6 for x in unicast(m, v, p)] + [*unicast(SWITCHS, v, CPU, True)]
        regs += [x for m in GROUPS.values() if r.random() < 0.4 for x in group_by_mac(m, v, members(r.random() < 0.5))]
    regs += [x for ip in GROUPS if r.random() < 0.5 for x in group_by_ip(ip, members(r.random() < 0.5))]
    regs += group_by_ip("239.5.6.7", 0, 0x0a000001)			# for one source alone: the chip doesn't forward by it
    gone = r.choice((members(0), members(1)))
    return regs + [x for how in ({}, {"clear": 1}) for x in (*group_by_ip(GONE[0], gone, **how), *group_by_mac(GONE[1], ONE, gone, **how))]


def frame(r, n):
    """A frame from a sender that nobody knows: (port, destination, VLAN number or None, priority, EtherType, what follows, how follow() is told)"""
    ip, group = r.choice([*GROUPS.items(), GONE])
    arp, other = (0x0806, bytes(46), {"dl_type": "0x0806"}), (0x88b5, bytes(46), {"dl_type": "0x88b5"})
    like = lambda kind: (kind, IPV4(r.choice((UDP, IGMP)), ip), {"dl_type": f"0x{kind:04x}"})		# what follows is as in an IPv4 packet, but it isn't one
    ipv4 = lambda proto, to: (0x0800, IPV4(proto, to), {"dl_type": "0x0800", "nw_proto": str(proto), "ip": to})
    kinds = [(ALL, arp), (ALL, other), (SWITCHS, ipv4(UDP, "10.0.0.2")), (r.choice([*KNOWN.values()]), ipv4(UDP, "10.0.0.3")), ("02:00:00:00:99:99", ipv4(UDP, "10.0.0.4")),
             (group, ipv4(UDP, ip)), (group, ipv4(UDP, ip)), (group, ipv4(IGMP, ip)), (group, other), (group, like(0x0806)), (group, like(0x8800)), ("33:33:00:00:00:01", (0x86dd, bytes(46), {"dl_type": "0x86dd"})),
             *((f"01:80:c2:00:00:{last}", other) for last in ("00", "02", "0e", "03"))]
    dst, (kind, rest, told) = r.choice(kinds)
    return r.choice(PORTS), dst, r.choice((None, None, 0, ONE, ONE, TWO, WITHOUT, NONE)), r.randrange(8), kind, rest, {**told, "src": f"02:00:00:01:{n >> 8:02x}:{n & 255:02x}"}


def way(flows, port, dst, vid, told):
    """follow(), which knows no IP addresses: of the flows for one, those that the frame's fits are left, without it"""
    ip = ipaddress.ip_address(told.get("ip", "0.0.0.0"))
    flows = [(t, p, [m for m in match if m[0] != "nw_dst"], a) for t, p, match, a in flows if all(ip in ipaddress.ip_network(m[1]) for m in match if m[0] == "nw_dst")]
    return follow(flows, port, dst, vid, **{k: v for k, v in told.items() if k != "ip"})


def on_the_wire(dst, vid, prio, kind, rest, told):
    return mac(dst) + mac(told["src"]) + (b"" if vid is None else b"\x81\x00" + (prio << 13 | vid).to_bytes(2, "big")) + kind.to_bytes(2, "big") + rest


class Chip(Sim):
    def write(self, *regs):
        for r in regs:
            for s, v in sfrs(*r):
                self.poke(f"s:{s:#x}", [v])

    def read(self, addr):
        for s, v in zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)):
            self.poke(f"s:{s:#x}", [v])
        return int.from_bytes(b"".join(self.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

    def dma(self, at, words):
        """From the ring to xdata 0x1000, as a firmware has it done"""
        for s, v in zip(range(0xb3, 0xb8), (0x00, 0x10, at & 0xff, at >> 8, words)):
            self.poke(f"s:{s:#x}", [v])
        return self.peek("x:0x1000", 8 * words)

    def fetch(self):
        """{source: (port, the frame without the CPU's tag)} of all that the CPU has got"""
        got = {}
        while self.read(0x7874):
            slot = self.read(0x787c)
            n = int.from_bytes(self.dma(8 * slot, 1)[4:6], "little")
            f = self.dma(8 * slot, 1 + (n + 7) // 8)[8:8 + n]
            assert f[12:15] == b"\x88\x99\x04", f.hex()
            got[f[6:12]] = f[19], f[:12] + f[20:]
            self.write((0x784c, 1))
        return got

    def learned(self):
        """{address: (port, VLAN)} of those in the table that no setup has put there"""
        rows = [[int(x, 16) for x in line.split()] for line in self.block("table dump l2")]
        return {(b & 0xffff).to_bytes(2, "big") + a.to_bytes(4, "big"): (b >> 30 | (c & 3) << 2, b >> 16 & 0xfff) for _, a, b, c in rows if a >> 16 == 1 and b >> 29 & 1}


def compare(rtlsim, d, seed):
    """One setup with its frames: [(what, the flows' word, what came)] where the two differ, and how many had which fate"""
    r, image = random.Random(seed), os.path.join(d, f"{seed}.bin")
    regs = setup(r)
    flows = compiled(rtlsim, image, regs)
    first = [f for f in flows if f[0] == 0]			# what table 0 alone hands the CPU it traps: that goes there whatever its VLAN
    has_cpu = {ONE, TWO}
    write_image(image, {}, LOOP)
    frames, fates, wrong = [frame(r, n) for n in range(FRAMES)], collections.Counter(), []
    with Chip(image, board=BOARD, rtlsim=rtlsim, args=["--quiet"]) as sim:
        sim.write(*regs)
        for p in PORTS:
            sim.link(p)
        taken = [sim.nic_inject(f[0], on_the_wire(*f[1:])) for f in frames]
        got, learned = sim.fetch(), sim.learned()
    for (port, dst, vid, prio, kind, rest, told), took in zip(frames, taken):
        to = way(flows, port, dst, vid, told)
        trapped, tags = any(who == "cpu" for who, _ in way(first, port, dst, vid, told)), [v for who, v in to if who == "cpu"]
        want = None
        if tags and (trapped or tags[0] is None or tags[0] in has_cpu):
            tag = b"" if tags[0] is None else b"\x81\x00" + ((prio if vid is not None else 0) << 13 | tags[0]).to_bytes(2, "big")
            want = port, (mac(dst) + mac(told["src"]) + tag + kind.to_bytes(2, "big") + rest).ljust(60 + len(tag) * (vid is None), b"\0")
        where = [(port, v) for who, v in to if who == "learn"]
        src = mac(told["src"])
        mine = got.get(src), [learned[src]] if src in learned else []
        fates[("trapped" if trapped else "taken" if want else "kept from it") + (", learned" if where else "")] += 1
        if mine != (want, where) or took != bool(want) or len(tags) > 1:
            wrong.append((seed, port, dst, vid, prio, hex(kind), told, "want", want and (want[0], want[1].hex()), where, "got", mine[0] and (mine[0][0], mine[0][1].hex()), mine[1], took))
    return wrong, fates


def alone(rtlsim, d):
    """What the flows can't say. With loop detection off and on: a loop probe, one with a VLAN tag, and a frame of the same
    type that isn't one. Then the first bytes of a frame with a tag, and frames from a group's address and from one that
    isn't a group's. Each: (was it taken, did the CPU get it, where was its sender learned)"""
    image, fates = os.path.join(d, "alone.bin"), []
    write_image(image, SWITCH, LOOP)
    with Chip(image, board=BOARD, rtlsim=rtlsim, args=["--quiet"]) as sim:
        sim.run(10)
        sim.link(4)

        def comes(vid, kind, rest, size=None, first="02:00"):
            src = f"{first}:00:01:00:{len(fates):02x}"
            took = sim.nic_inject(4, on_the_wire(ALL, vid, 0, kind, rest, {"src": src})[:size])
            fates.append((took, mac(src) in sim.fetch(), sim.learned().get(mac(src))))
        for on in 0, 1:
            sim.write((RLDP, on))
            for vid, protocol in (None, 0x23), (1, 0x23), (None, 0x01):
                comes(vid, 0x8899, bytes((protocol, 1, 2, 3, 4, 5, 6)) + bytes(39))
        for size in 13, 14, 15, 16, 18:
            comes(0x101, 0x88b5, bytes(42), size)
        for first in "03:00", "02:01":
            comes(None, 0x88b5, bytes(46), first=first)
    return fates


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-intake-") as d:
        with ThreadPoolExecutor(4) as pool:
            done = [*pool.map(lambda seed: compare(a.rtlsim, d, seed), range(SETUPS))]
        wrong, fates = [x for w, _ in done for x in w], sum((f for _, f in done), collections.Counter())
        check(not wrong, f"{sum(fates.values())} frames into {SETUPS} switches: the CPU gets what the flows say, and the table has the senders that they learn; {len(wrong)} don't "
                         f"({', '.join(f'{n} {what}' for what, n in sorted(fates.items()))}) {wrong[:3] or ''}")
        check(len(fates) == 6 and min(fates.values()) >= 20, "and there were enough of each kind")
        off, on, short, group = (fates := alone(a.rtlsim, d))[:3], fates[3:6], fates[6:11], fates[11:]
        every = True, True, (4, 1)
        check(off == [every] * 3, f"loop detection off: a loop probe is a frame like any other {off}")
        check(on == [(True, False, None), (False, False, None), every],
              f"on: the chip keeps it, and its sender isn't learned. A frame of the same type that isn't a probe goes on as ever {on}")
        check(short == [(False, False, None), every, (False, False, (4, 0x100)), (False, False, (4, 0x101)), (False, False, (4, 0x101))],
              f"13, 14, 15, 16 and 18 bytes of one with a tag for VLAN 257: too short to be one, and zeros up to 60 bytes, as on a cable {short}")
        check(group == [(True, True, None), every], f"a sender that is a group's address isn't learned {group}")
    print("test_intake: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
