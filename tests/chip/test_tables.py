#!/usr/bin/env python3
"""test_tables.py - the VLAN and address tables (src/sys/tables.h), without a firmware.

    tests/chip/test_tables.py [--rtlsim build/rtlsim]

What RTLPlayground's test/hw_mock.c and doc/l2.md say of them, and the notes
in tables.cpp of what was measured on a switch:

- a VLAN's word reads back, and is no other VLAN's;
- an address is looked up by MAC and VLAN: found, with its words and its index;
  or not, which has a bit of its own, and leaves the key in the output;
- each of 80 addresses, and two multicast groups, is where an RTL8372 had it;
- a row of the table has four places. The fifth address of one and those after it
  get one of 64 more, by a write and from a frame alike, until these are taken or
  if the chip is told not to use them. A walk finds them as an RTL8372 did, and
  a group that is in one is cleared by that index and by no other;
- written again it replaces itself, written with age 0 it is gone, and so it
  is once cleared, which leaves the outputs as they were;
- the walk by index gives the next entry, round the end, and method 3 has
  unicast ones only; a write by index replaces the entry that sits there;
- the other methods have the entry at an index, groups only, kept by their MAC
  or by their IP address, and the unicast ones of one port;
- a read by index with the clear bit set gives what is at that very index, also
  nothing, and takes it out, a static address too, and says so;
- an IP multicast group has a key of its own, and is cleared by its index;
- tools/hwprobe.py, which reads a real switch's table, finds them all;
- a flush takes the addresses of its ports, static ones only when told to. With
  --stale-flush N every Nth takes those of the ports that its register had
  before, and says so, unless the ports were written first;
- an RTL8224's SerDes command, which a firmware polls for, is done at once.
"""
import os, sys
from chip import Chip, check, results, HERE
sys.path.insert(0, os.path.join(HERE, "../../tools"))
import hwprobe

CTRL, METHOD, IN, OUT = 0x5cac, 0x5cb0, (0x5cb8, 0x5cbc, 0x5cc0), (0x5ccc, 0x5cd0, 0x5cd4)
FLUSH, WHICH, GO = 0x53d4, 0x53dc, 1 << 16		# the ports; static ones, too; do it
VLAN, L2, WRITE = 3 << 8, 4 << 8, 2		# TBL_CTRL: the table, a write; bit 0 executes
BY_MAC, NEXT, NEXT_UNICAST, CLEAR = 0, 2 << 14, 3 << 14, 1 << 18
HIT, MISS = 0x1000, 0x2000
LIMITS, NO_MORE = 0x5350, 1 << 5		# the chip has no use for the 64 more places
MORE = 0x1000				# the first of them
A, B, NONE = "02:00:00:00:0a:01", "02:00:00:00:0b:02", "02:00:00:00:0c:03"

# Where an RTL8372 had addresses that it had learned, each time from an empty table on and in this order: BASE at 990, and then
# BASE with that bit changed, others, and BASE in other VLANs
BASE = 0x02534b3a6000
BITS = ("0:994 1:998 2:980 3:9b0 4:9d0 5:910 6:890 7:b90 8:d90 9:190 10:995 11:999 12:981 13:9b1 14:9d1 15:911",
        "16:890 17:b90 18:d90 19:190 20:994 21:998 22:980 23:9b0 24:9d0 25:910 26:891 27:b91 28:d91 29:191 30:995 31:999",
        "32:980 33:9b0 34:9d0 35:910 36:890 37:b90 38:d90 39:190 41:998 42:981 43:9b1 44:9d1 45:911 46:891 47:b91")
OTHERS = "ccd81bbeb03c:21c e2509cba6f5e:2b8 1af864a32301:de0 3e14c3cb7e23:6b4 3c008138c0d3:f38 7062c2f2a627:968 b2f3da371c3b:888 " \
         "bcc499c03f4b:1d8 6e034570dfc6:b14 c4165c27745c:778 50f9e1bf3555:8d0 2af65f98f452:594 8e5efaf0a938:920 d632086fe50d:db0 " \
         "bada4f27baeb:490 9a606d5eac99:7f0"
VLANS = "3:190 2:590 4:d94 8:d98 16:d80 32:db0 64:dd0 128:d10 256:c90 512:f90 1024:991 2048:591"


def entry(mac, vid, port, age=7, static=0):
    """The three words of a unicast address"""
    m = bytes.fromhex(mac.replace(":", ""))
    return (int.from_bytes(m[2:], "big"), (port & 3) << 30 | 1 << 29 | vid << 16 | m[0] << 8 | m[1], static << 16 | age << 2 | port >> 2)


def group(ip, ports, source=0):
    """... and of an IP multicast group"""
    i = [int(x) for x in ip.split(".")]
    return source, (ports & 3) << 30 | 1 << 28 | (i[0] & 15) << 24 | i[1] << 16 | i[2] << 8 | i[3], ports >> 2


def index(said):
    """The index in a command's answer"""
    return said & 0xfff | (MORE if said & MISS else 0)


def mate(i, mac=0x02534b3c9200):
    """Another address of the same row: a bit and the one ten places up change, and a row is the XOR of a key's groups of ten bits"""
    return f"{mac ^ i ^ i << 10:012x}"


class Tables(Chip):
    learning = False

    def do(self, cmd, method, words=(0, 0, 0), index=0):
        """One table command: what it says of its result, and the three output words"""
        for r, w in zip(IN, words):
            self.write(r, w)
        self.write(METHOD, self.read(METHOD) & 0x3fff | method)		# the result's bits stay, as with a firmware
        self.write(CTRL, index << 16 | L2 | cmd | 1)
        return self.read(METHOD) & 0x3fff, tuple(self.read(r) for r in OUT)

    def lookup(self, words):
        return self.do(0, BY_MAC, words)

    def l2(self):
        """The table as it is: {index: words}"""
        return {int(i, 16): tuple(int(w, 16) for w in ws) for i, *ws in (l.split() for l in self.block("table dump l2"))}

    def learns(self, *macs):
        """A frame from each, in on port 4"""
        if not self.learning:
            self.learning = True
            self.link(4, True)
            self.write(0x5310, 0xfffff)		# every port forwards
            for r in range(0x4e1c, 0x4e30, 4):
                self.write(r, 0x001001)		# PVID 1
            self.run(1)
        for m in macs:
            self.nic_inject(4, b"\xff" * 6 + bytes.fromhex(m) + b"\x88\xb5" + bytes(46))

    def said(self, kind):
        """What the chip has found of this kind"""
        return [text for _, k, text in self.checks() if k == kind]


class Probe(hwprobe.Switch):
    """tools/hwprobe.py on this chip, where it has a real switch's registers by the web page's console"""
    def __init__(self, c):
        self.regset = c.write
        self.regget = lambda *regs: [c.read(r) for r in regs] if len(regs) > 1 else c.read(regs[0])


def vlans(rtlsim):
    with Tables(rtlsim) as c:
        for vid, word in ((100, 0x02030a55), (101, 0x02000001)):
            c.write(IN[0], word)
            c.write(CTRL, vid << 16 | VLAN | WRITE | 1)
        got = []
        for vid in (100, 101, 102):
            c.write(CTRL, vid << 16 | VLAN | 1)
            got.append(c.read(OUT[0]))
        check(got == [0x02030a55, 0x02000001, 0] and c.read(CTRL) & 1 == 0, f"VLANs 100 and 101 read back, 102 is empty {[hex(g) for g in got]}")


def addresses(rtlsim):
    with Tables(rtlsim) as c:
        a, b = entry(A, 1, 4), entry(B, 1, 6, static=1)
        wrote = [c.do(WRITE, BY_MAC, w) for w in (a, b)]
        ia, ib = (s & 0xfff for s, _ in wrote)
        check([w[0] & ~0xfff for w in wrote] == [HIT, HIT] and c.l2() == {ia: a, ib: b}, f"two addresses written, at the indexes {ia:#x} and {ib:#x}")
        check(c.lookup(entry(A, 1, 0)) == (HIT | ia, a), "one looked up: found, with its words and its index")
        miss = entry(NONE, 1, 0)
        got = c.lookup(miss)
        check(got == (MISS, (*miss[:2], 0)), f"one that isn't there: the miss bit, index 0, and the key in the output {got}")
        check(c.lookup(entry(A, 2, 0))[0] == MISS, "the first in another VLAN: not there")
        moved = entry(A, 1, 8)
        check(c.do(WRITE, BY_MAC, moved)[0] == HIT | ia and c.l2() == {ia: moved, ib: b}, "written again with another port: still one entry, in its place")

        before = c.lookup(entry(A, 1, 0))
        got = c.do(WRITE, BY_MAC | CLEAR, entry(B, 1, 0), ib)
        check(got == before and c.l2() == {ia: moved}, "the other cleared: it is gone, and the outputs are as they were")
        c.do(WRITE, BY_MAC | CLEAR, entry(B, 1, 0), ib)
        check(c.l2() == {ia: moved}, "cleared once more: nothing happens")
        c.do(WRITE, BY_MAC, entry(A, 1, 0, age=0))
        check(c.l2() == {}, "the first written with age 0: gone, too")


def by_index(rtlsim):
    with Tables(rtlsim) as c:
        a, b, g = entry(A, 1, 4), entry(B, 1, 6), group("239.1.2.3", 1 << 4)
        ia, ib, ig = (c.do(WRITE, BY_MAC, w)[0] & 0xfff for w in (a, b, g))
        order = sorted(((ia, a), (ib, b), (ig, g)))
        first, second, third = order
        got = [c.do(0, NEXT, index=i) for i in (0, first[0] + 1, third[0], third[0] + 1)]
        check(got == [(HIT | i, w) for i, w in (first, second, third, first)], "the walk: the next entry from an index on, then round to the first")
        unicast = [e for e in order if e[1] != g]
        got = [c.do(0, NEXT_UNICAST, index=i) for i in (0, unicast[0][0] + 1, unicast[1][0] + 1)]
        check(got == [(HIT | i, w) for i, w in (*unicast, unicast[0])], "the walk for unicast addresses: the group isn't in it")

        new = entry(NONE, 5, 7, static=1)
        c.do(WRITE, NEXT, new, ia)
        check(c.l2() == {ia: new, ib: b, ig: g}, "a write by index: the new entry sits where the old one was")
        check(c.lookup(entry(A, 1, 0))[0] == MISS and c.lookup(entry(NONE, 5, 0))[0] == HIT | ia, "the old one isn't found any more, the new one is")
        free = next(i for i in range(4096) if i not in c.l2())
        c.do(WRITE, NEXT, a, free)
        check(c.l2() == {ia: new, ib: b, ig: g, free: a}, "a write to a free index: one entry more")
        c.do(WRITE, NEXT, (0, 0, 0), free)
        c.do(WRITE, NEXT, (0, 0, 0), ia)
        check(c.l2() == {ib: b, ig: g}, "a write of an entry that isn't valid: the one there is gone")


def kinds(rtlsim):
    """Each of the methods 1 to 7, in a table that has an entry of each kind"""
    with Tables(rtlsim) as c:
        check(c.do(0, NEXT) == (MISS | 0x03f, (0, 0, 0)), "a walk through an empty table: nothing, and it ends at the last index")
        kinds = (("one", entry(A, 1, 4)), ("static", entry(B, 1, 9, static=1)), ("by IP", group("239.1.2.3", 1 << 4)), ("by MAC", entry("01:00:5e:01:02:04", 1, 4)))
        names = {(c.do(WRITE, BY_MAC, w)[0] & 0xfff, w): name for name, w in kinds}
        there = {i: w for i, w in names}

        def walk(method, port=0):
            """What it gives from the first place on, until it begins anew"""
            got, i = [], 0
            while True:
                said, words = c.do(0, method << 14 | port << 19, index=i)
                if not said & HIT or index(said) < i:
                    return sorted(got)
                i = index(said)
                got.append(names.get((i, words), "?"))
                i += 1

        got = [walk(method) for method in (2, 3, 4, 5, 6)]
        check(got == [["by IP", "by MAC", "one", "static"], ["one", "static"], ["by MAC"], ["by IP"], ["by IP", "by MAC"]],
              f"the walks for all, for unicast addresses, for groups by their MAC address, by their IP address, and both {got}")
        got = {port: w for port in range(10) if (w := walk(7, port))}
        check(got == {4: ["one"], 9: ["static"]}, f"the walk for one port: its unicast addresses {got}")
        free = next(i for i in range(4096) if i not in there)
        got = {i: c.do(0, 1 << 14, index=i) for i in (*there, free, 0x1005)}
        check(got == {**{i: (HIT | i, w) for i, w in names}, free: (free, (0, 0, 0)), 0x1005: (MISS | 5, (0, 0, 0))},
              "a read of one index: what is there, whatever its kind, or that nothing is, by the index without the hit bit")
        got = [c.do(0, 7 << 14 | 5 << 19, index=i)[0] for i in (0, 1, 0x800, 0x1000, 0x1005)]
        check(got == [MISS | 0x03f, 0, 0x7ff, 0xfff, MISS | 4], f"a walk that finds nothing goes once round: it ends at the index before the one it began at {[hex(g) for g in got]}")


def read_clears(rtlsim):
    with Tables(rtlsim) as c:
        a, b, g = entry(A, 1, 4), entry(B, 1, 6, static=1), group("239.1.2.3", 1 << 4)
        ia, ib, ig = (c.do(WRITE, BY_MAC, w)[0] & 0xfff for w in (a, b, g))
        all3, free = {ia: a, ib: b, ig: g}, next(i for i in range(4096) if i not in (ia, ib, ig))
        c.lookup(entry(A, 1, 0))
        got = c.do(0, NEXT_UNICAST | CLEAR, index=free)
        check(got == (HIT | free, (0, 0, 0)) and c.l2() == all3, f"a read of a free index with the clear bit: found, and empty {got}")
        check(not c.said("read-clears"), "nothing was deleted, and nothing said")
        got = c.do(0, NEXT_UNICAST | CLEAR, index=ia), c.do(0, NEXT_UNICAST | CLEAR, index=ib)
        check(got == ((HIT | ia, a), (HIT | ib, b)) and c.l2() == {ig: g}, "an address and a static one: each is given, and gone then")
        said = c.said("read-clears")
        check([t.split()[2] for t in said] == [f"{i:03x}" for i in (ia, ib)], f"and it says so, with the index {said}")
        check(c.do(0, NEXT_UNICAST | CLEAR, index=ia) == (HIT | ia, (0, 0, 0)), "the first once more: empty")
        check(c.lookup(a)[0] == MISS and c.do(0, NEXT, index=0) == (HIT | ig, g), "without the bit a read deletes nothing, and the walk goes on to the next entry")
        got = c.do(0, NEXT_UNICAST | CLEAR, index=ig)
        check(got == (HIT | ig, g) and c.l2() == {}, f"a group's index, when unicast addresses are asked for: it is given, and gone as well {got}")


def places(rtlsim):
    pairs = lambda line, base: [(int(k, base), int(at, 16)) for k, at in (x.split(":") for x in line.split())]
    rounds = [[(BASE ^ 1 << bit, 1, at) for bit, at in pairs(line, 10)] for line in BITS]
    rounds += [(mac, 1, at) for mac, at in pairs(OTHERS, 16)], [(BASE, vid, at) for vid, at in pairs(VLANS, 10)]
    n, wrong = 0, []
    with Tables(rtlsim) as c:
        for r in rounds:
            c.write(FLUSH, GO | 0x3ff)
            for mac, vid, at in [(BASE, 1, 0x990)] + r:
                got = index(c.do(WRITE, BY_MAC, entry(f"{mac:012x}", vid, 4))[0])
                n += 1
                if got != at:
                    wrong.append(f"{mac:012x} in VLAN {vid}: at {got:03x}, not {at:03x}")
    check(n == 80 and not wrong, f"{n} addresses are where an RTL8372 had them {wrong[:3]}")


def more_places(rtlsim):
    nine = [mate(i) for i in (0, 1, 2, 4, 8, 16, 32, 64, 128)]
    at = [*range(0x760, 0x764), *range(MORE, MORE + 5)]
    with Tables(rtlsim) as c:
        c.do(WRITE, NEXT, entry(A, 1, 4, static=1), 0)
        c.do(WRITE, NEXT, entry(B, 1, 4, static=1), 0x64c)
        said = [c.do(WRITE, BY_MAC, entry(m, 1, 4))[0] for m in nine]
        check(said == [HIT | i for i in at[:4]] + [HIT | MISS | i for i in range(5)] and [*map(index, said)] == at,
              f"nine addresses of one row: four fill it, and five are in the 64 more places, which a bit more says {[*map(hex, said)]}")
        check([c.lookup(entry(m, 1, 0)) for m in nine] == [(s, entry(m, 1, 4)) for s, m in zip(said, nine)], "each is found there")
        want = {0: HIT, 0x300: HIT | 0x64c, 0xfff: HIT | MISS, **{MORE + i: HIT | MISS | i for i in range(5)}, 0x1005: HIT, 0x1010: HIT, 0x103f: HIT,
                0x1040: HIT | MISS | 0x40, 0x1fff: HIT}
        got = {i: c.do(0, NEXT_UNICAST, index=i)[0] for i in want}
        check(got == want, f"the walk, as on an RTL8372: behind the last of them it begins anew, and from 1040 on they come again {[f'{i:x}: {g:x}' for i, g in got.items() if g != want[i]]}")

        c.do(WRITE, BY_MAC, entry(nine[5], 1, 0, age=0))
        got = c.do(0, NEXT_UNICAST | CLEAR, index=MORE + 3)
        check(got == (HIT | MISS | 3, entry(nine[7], 1, 4)) and c.said("read-clears")[0].split()[2] == "1003", f"one is deleted, and another read with the clear bit {got}")
        c.do(WRITE, NEXT, (0, 0, 0), MORE + 4)
        left = {0: entry(A, 1, 4, static=1), 0x64c: entry(B, 1, 4, static=1), **{i: entry(m, 1, 4) for i, m in zip(at, nine)}}
        for i in (1, 3, 4):
            del left[MORE + i]
        check(c.l2() == left, f"and one by its index: these three are gone, and no other {[*map(hex, c.l2().keys() ^ left.keys())]}")
        c.do(WRITE, BY_MAC, entry(nine[1], 1, 0, age=0))
        got = [index(c.do(WRITE, BY_MAC, entry(mate(i), 1, 4))[0]) for i in (256, 257, 258)]
        check(got == [0x761, MORE + 1, MORE + 3], f"new ones get what is free: a place in the row first, then the lowest of the 64 {[*map(hex, got)]}")
        c.write(FLUSH, GO | 1 << 4)
        check(c.l2().keys() == {0, 0x64c}, "a flush of their port takes them all")

    for how, put in (("written", lambda c, macs: [c.do(WRITE, BY_MAC, entry(m, 1, 4)) for m in macs]), ("learned from frames", lambda c, macs: c.learns(*macs))):
        with Tables(rtlsim) as c:
            put(c, nine)
            check(c.l2() == {i: entry(m, 1, 4) for i, m in zip(at, nine)}, f"{how}: the same places")
            c.write(FLUSH, GO | 1 << 4)
            c.write(LIMITS, NO_MORE)
            put(c, nine)
            check(c.l2() == {i: entry(m, 1, 4) for i, m in zip(at[:4], nine)}, "... and when the chip has no use for the 64, those of the row alone")
            c.write(FLUSH, GO | 1 << 4)
            c.write(LIMITS, 0)
            many = [mate(i) for i in range(69)]
            put(c, many)
            check(c.l2() == {i: entry(m, 1, 4) for i, m in zip([*at[:4], *range(MORE, MORE + 64)], many)} and c.lookup(entry(many[68], 1, 0))[0] == MISS,
                  "... and of 69 of one row, 68 are known")
    with Tables(rtlsim) as c:
        c.learns(*(f"{0x020000000000 + i:012x}" for i in range(4161)))
        check(c.l2().keys() == {*range(MORE + 64)} and c.lookup(entry("020000001040", 1, 0))[0] == MISS, "4160 addresses that follow each other fill the table, and the next one has no place")


def group_places(rtlsim):
    first, full = group("239.83.75.2", 1 << 6), group("239.83.75.1", 1 << 6)
    with Tables(rtlsim) as c:
        check(index(c.do(WRITE, BY_MAC, first)[0]) == 0x25c, "a multicast group is where an RTL8372 had it")
        nine = [mate(i, 0x02534b3c9343) for i in (0, 1, 2, 4, 8, 16, 32, 64, 128)]
        at = [index(c.do(WRITE, BY_MAC, entry(m, 1, 5))[0]) for m in nine]
        said = c.do(WRITE, BY_MAC, full)[0]
        check(at == [*range(0x26c, 0x270), *range(MORE, MORE + 5)] and said == HIT | MISS | 5, f"another one, whose row has nine addresses, is in the 64 more places, as there {said:x}")
        there, probe = c.l2(), Probe(c)
        check([i for i, *_ in probe.l2_walk()] == at, "tools/hwprobe.py lists the nine, each at its index")
        got = probe.l3mc_lookup("239.83.75.1")[:2], probe.l2_read(MORE + 2, 1)
        check(got[0] == (True, MORE + 5) and (hwprobe.place(got[1][0]), *got[1][1:]) == (MORE + 2, *there[MORE + 2]), f"... and finds the group, and reads the one at an index {got}")
        c.do(WRITE, BY_MAC | CLEAR, full, 5)
        check(c.l2() == there and c.lookup(full) == (said, full), "cleared with the index's lower 12 bits it stays")
        c.do(WRITE, BY_MAC | CLEAR, full, MORE + 5)
        del there[MORE + 5]
        check(c.l2() == there and c.lookup(full)[0] == MISS, "cleared with all 13 it is gone, and nothing else")
        probe.l3mc_write("239.83.75.1", mask=1 << 6)
        again = c.l2()
        probe.l3mc_delete(MORE + 5)
        check(again == {**there, MORE + 5: full} and c.l2() == there, "... and so it is when tools/hwprobe.py has written it, and deletes it")


def groups(rtlsim):
    with Tables(rtlsim) as c:
        g, other = group("239.1.2.3", 1 << 4), group("239.1.2.4", 0)
        ig = c.do(WRITE, BY_MAC, g)[0] & 0xfff
        check(c.lookup(group("239.1.2.3", 0)) == (HIT | ig, g), "a multicast group looked up: found, with its ports")
        got = c.lookup(other)
        check(got == (MISS, (*other[:2], 0)), f"one that isn't there: the miss bit, and the key in the output {got}")
        two = group("239.1.2.3", 1 << 4 | 1 << 8)
        check(c.do(WRITE, BY_MAC, two)[0] == HIT | ig and c.l2() == {ig: two}, "written again with a port more: still one entry")
        c.do(WRITE, BY_MAC | CLEAR, group("239.1.2.3", 0), 0 if ig else 1)
        there = c.l2()
        c.do(WRITE, BY_MAC | CLEAR, group("239.1.2.3", 0), ig)
        check(there == {ig: two} and c.l2() == {}, "cleared with another index it stays, with its own it is gone")


class Flushed(Tables):
    """Two ports with an address each. flushed() says whose are gone after these writes to the register"""
    def flushed(self, *writes, which=0, static=0):
        both = {4: entry(A, 1, 4, static=static), 6: entry(B, 1, 6, static=static)}
        for w in both.values():
            self.do(WRITE, BY_MAC, w)
        self.write(WHICH, which)
        for v in writes:
            self.write(FLUSH, v)
        there = self.l2().values()
        return [p for p, w in both.items() if w not in there]


def flushes(rtlsim):
    four, six = 1 << 4, 1 << 6
    with Flushed(rtlsim) as c:
        got = [c.flushed(GO | p) for p in (four, six, four | six, 1 << 5, 0)]
        check(got == [[4], [6], [4, 6], [], []] and c.read(FLUSH) == 0, f"a flush takes the addresses of its ports, and is done at once {got}")
        got = [c.flushed(four | six), c.flushed(GO | four, static=1), c.flushed(GO | four, which=4, static=1)]
        check(got == [[], [], [4]] and c.read(FLUSH) == four, f"the ports without the go: none; static ones stay, and go when told to {got}")
        check(not c.said("stale-flush"), "each of these took the ports that it was for")
    with Flushed(rtlsim, args=["--stale-flush", "1"]) as c:
        got = [c.flushed(GO | p) for p in (four, six, six, four)]
        check(got == [[], [4], [6], [6]] and c.read(FLUSH) == four, f"--stale-flush 1: each takes what the register had before, at first nothing {got}")
        said = c.said("stale-flush")
        check([t.split()[5] + t.split()[7] for t in said] == ["010000,", "040010,", "010040,"], f"and says so, if that is another port {said}")
        got = [c.flushed(p, GO | p) for p in (six, four, four | six)]
        check(got == [[6], [4], [4, 6]] and len(c.said("stale-flush")) == 3, f"with the ports written first each is right {got}")
        c.powercut()
        check(c.flushed(GO | four) == [] and len(c.said("stale-flush")) == 4, "the same after a power cut: the first takes nothing")
    with Flushed(rtlsim, args=["--stale-flush", "3"]) as c:
        got = [c.flushed(GO | p) for p in (four, six) * 4]
        check(got == [[4], [6], [6], [6], [4], [4], [4], [6]], f"--stale-flush 3: the third and the sixth of eight are wrong {got}")


def serdes(rtlsim):
    with Chip(rtlsim) as c:
        smi = ((0xc2, 0x03), (0xc3, 0xf8), (0xc4, 30 << 3))		# register 0x3f8 in MMD 30
        c.sfr(*smi, (0xc5, 1 << 4), (0xa6, 0x91), (0xa7, 0x23), (0xa0, 11))
        c.sfr(*smi, (0xa5, 4), (0xa0, 9))
        got = c.peek("s:0xa6", 1) + c.peek("s:0xa7", 1)
        check(got == b"\x11\x23", f"an RTL8224's SerDes command: its busy bit is clear at once ({got.hex()})")


if __name__ == "__main__":
    sys.exit(results("test_tables", vlans, addresses, by_index, kinds, read_clears, places, more_places, groups, group_places, flushes, serdes))
