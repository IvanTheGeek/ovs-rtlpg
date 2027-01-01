#!/usr/bin/env python3
"""test_tables.py - the VLAN and address tables (src/sys/tables.h), without a firmware.

    tests/chip/test_tables.py [--rtlsim build/rtlsim]

What RTLPlayground's test/hw_mock.c and doc/l2.md say of them, and the notes
in tables.cpp of what was measured on a switch:

- a VLAN's word reads back, and is no other VLAN's;
- an address is looked up by MAC and VLAN: found, with its words and its index;
  or not, which has a bit of its own, and leaves the key in the output;
- written again it replaces itself, written with age 0 it is gone, and so it
  is once cleared, which leaves the outputs as they were;
- the walk by index gives the next entry, round the end, and method 3 has
  unicast ones only; a write by index replaces the entry that sits there;
- a read by index with the clear bit set gives what is at that very index, also
  nothing, and takes it out, a static address too, and says so;
- an IP multicast group has a key of its own, and is cleared by its index;
- a flush takes the addresses of its ports, static ones only when told to. With
  --stale-flush N every Nth takes those of the ports that its register had
  before, and says so, unless the ports were written first;
- an RTL8224's SerDes command, which a firmware polls for, is done at once.
"""
import sys
from chip import Chip, check, results

CTRL, METHOD, IN, OUT = 0x5cac, 0x5cb0, (0x5cb8, 0x5cbc, 0x5cc0), (0x5ccc, 0x5cd0, 0x5cd4)
FLUSH, WHICH, GO = 0x53d4, 0x53dc, 1 << 16		# the ports; static ones, too; do it
VLAN, L2, WRITE = 3 << 8, 4 << 8, 2		# TBL_CTRL: the table, a write; bit 0 executes
BY_MAC, NEXT, NEXT_UNICAST, CLEAR = 0, 2 << 14, 3 << 14, 1 << 18
HIT, MISS = 0x1000, 0x2000
A, B, NONE = "02:00:00:00:0a:01", "02:00:00:00:0b:02", "02:00:00:00:0c:03"


def entry(mac, vid, port, age=7, static=0):
    """The three words of a unicast address"""
    m = bytes.fromhex(mac.replace(":", ""))
    return (int.from_bytes(m[2:], "big"), (port & 3) << 30 | 1 << 29 | vid << 16 | m[0] << 8 | m[1], static << 16 | age << 2 | port >> 2)


def group(ip, ports, source=0):
    """... and of an IP multicast group"""
    i = [int(x) for x in ip.split(".")]
    return source, (ports & 3) << 30 | 1 << 28 | (i[0] & 15) << 24 | i[1] << 16 | i[2] << 8 | i[3], ports >> 2


class Tables(Chip):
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

    def said(self, kind):
        """What the chip has found of this kind"""
        return [text for _, k, text in self.checks() if k == kind]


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


def read_clears(rtlsim):
    with Tables(rtlsim) as c:
        a, b, g = entry(A, 1, 4), entry(B, 1, 6, static=1), group("239.1.2.3", 1 << 4)
        ia, ib, ig = (c.do(WRITE, BY_MAC, w)[0] & 0xfff for w in (a, b, g))
        all3, free = {ia: a, ib: b, ig: g}, next(i for i in range(4096) if i not in (ia, ib, ig))
        c.lookup(entry(A, 1, 0))
        got = c.do(0, NEXT_UNICAST | CLEAR, index=free)
        check(got == (HIT | free, (0, 0, 0)) and c.l2() == all3, f"a read of a free index with the clear bit: found, and empty {got}")
        got = c.do(0, NEXT_UNICAST | CLEAR, index=ig)
        check(got == (HIT | ig, (0, 0, 0)) and c.l2() == all3, f"a group's index, when unicast addresses are asked for: the same, and the group stays {got}")
        check(not c.said("read-clears"), "nothing was deleted, and nothing said")
        got = c.do(0, NEXT_UNICAST | CLEAR, index=ia), c.do(0, NEXT_UNICAST | CLEAR, index=ib)
        check(got == ((HIT | ia, a), (HIT | ib, b)) and c.l2() == {ig: g}, "an address and a static one: each is given, and gone then")
        said = c.said("read-clears")
        check([t.split()[2] for t in said] == [f"{i:03x}" for i in (ia, ib)], f"and it says so, with the index {said}")
        check(c.do(0, NEXT_UNICAST | CLEAR, index=ia) == (HIT | ia, (0, 0, 0)), "the first once more: empty")
        check(c.lookup(a)[0] == MISS and c.do(0, NEXT, index=0) == (HIT | ig, g), "without the bit a read deletes nothing, and the walk goes on to the next entry")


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
    sys.exit(results("test_tables", vlans, addresses, by_index, read_clears, groups, flushes, serdes))
