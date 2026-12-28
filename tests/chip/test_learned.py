#!/usr/bin/env python3
"""test_learned.py - the chip counts the addresses that it has learned (src/sys/tables.h), without a firmware.

    tests/chip/test_learned.py [--rtlsim build/rtlsim]

The test is the firmware: it reads and writes the switch core's registers
through the SFRs (src/sys/switch_core.h), and the image only idles. A port's
count is at 0x53ac + 4 * port, that of all of them at 0x537c. They have to be
what the L2 table has:

- the addresses that frames brought, one that moved for its new port alone;
- none that is static, and no multicast group, which nobody learned;
- all of them, also when they are more than a byte holds;
- none that the firmware has deleted, or had the chip forget.
"""
import argparse, os, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

P, Q = 4, 5			# physical ports
PORT_COUNT, COUNT, FLUSH = 0x53ac, 0x537c, 0x53d4
failures = 0


def check(got, want, msg):
    global failures
    print(("PASS  " if got == want else "FAIL  ") + msg + ("" if got == want else f": {got}, not {want}"))
    failures += got != want


def mac(n):
    return b"\x02\0\0\0" + n.to_bytes(2, "big")


class Chip(Sim):
    def sfr(self, *writes):
        for s, v in writes:
            self.poke(f"s:{s:#x}", [v])

    def write(self, addr, val):
        self.sfr(*zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))

    def read(self, addr):
        self.sfr(*zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
        return int.from_bytes(b"".join(self.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

    def entry(self, a, b, c, index=None):
        """A table entry's three words, written as a firmware does: where its key belongs, or at that index"""
        at = (0, 0) if index is None else (1 << 14, index << 16)
        for r, v in ((0x5cb0, at[0]), (0x5cb8, a), (0x5cbc, b), (0x5cc0, c), (0x5cac, at[1] | 4 << 8 | 3)):
            self.write(r, v)

    def unicast(self, m, port, static=0, age=7):
        self.entry(int.from_bytes(m[2:], "big"), (port & 3) << 30 | 1 << 29 | 1 << 16 | m[0] << 8 | m[1], static << 16 | age << 2 | port >> 2)

    def teach(self, port, *macs, tag=b""):
        """A frame from each of them, in on that port"""
        for m in macs:
            self.nic_inject(port, b"\xff" * 6 + m + tag + b"\x08\x00" + bytes(46))

    def table(self):
        """The L2 table's entries: index and the three words"""
        return [[int(x, 16) for x in l.split()] for l in self.block("table dump l2")]

    def counts(self):
        """The ports' counts, without those that are 0, and the count of all"""
        n = {p: self.read(PORT_COUNT + 4 * p) for p in range(10)}
        return {p: v for p, v in n.items() if v}, self.read(COUNT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.NamedTemporaryFile(prefix="rtlsim-learned-") as image:
        image.write(b"\x00\x40" + b"\x00\x80\xfd")		# the header; nop, and back to it: a jump to itself would halt
        image.flush()
        with Chip(image.name, rtlsim=a.rtlsim, stderr=subprocess.DEVNULL) as c:
            for p in (P, Q):
                c.link(p, True)
            c.write(0x5310, 0xfffff)		# MSTP_STATES: every port forwards
            for r in range(0x4e1c, 0x4e30, 4):
                c.write(r, 0x001001)		# PVID 1
            c.run(1)
            check(c.counts(), ({}, 0), "nobody has said anything: no port has an address")
            c.teach(P, mac(1), mac(2), mac(3), mac(1))
            c.teach(Q, mac(4), mac(5))
            check(c.counts(), ({P: 3, Q: 2}, 5), "three talk on one port, and two on another")
            c.teach(P, mac(4))
            check(c.counts(), ({P: 4, Q: 1}, 5), "one of the two moves over to the first port")
            c.teach(P, mac(4), tag=b"\x81\x00\x00\x02")
            check(c.counts(), ({P: 5, Q: 1}, 6), "it talks in VLAN 2 as well, which is an address more")
            c.unicast(mac(6), P, static=1)
            c.entry(0xc2000002, 1 << P << 30 & 0xffffffff | 1 << 29 | 1 << 16 | 0x0180, 1 << P >> 2)		# 01:80:c2:00:00:02, to that port
            c.entry(0, 1 << 28 | 0xf << 24 | 0x010203, 1 << P >> 2)		# 239.1.2.3, from any source
            check(c.counts(), ({P: 5, Q: 1}, 6), "a static address and two multicast groups on the first port don't count")
            c.unicast(mac(1), P, static=1)
            check(c.counts(), ({P: 4, Q: 1}, 5), "nor does a learned one that is made static")
            c.unicast(mac(2), P, age=0)
            i, wa, wb, wc = next(e for e in c.table() if e[1:2] == [3])
            c.entry(wa, wb, wc & ~(7 << 2), i)
            check(c.counts(), ({P: 2, Q: 1}, 3), "two are deleted, by an entry of age 0: one by its address, one by its index")
            c.teach(Q, *(mac(n) for n in range(0x100, 0x300)))
            n = sum(wb >> 30 | (wc & 3) << 2 == Q for _, _, wb, wc in c.table())
            check((n > 300, c.counts()), (True, ({P: 2, Q: n}, n + 2)), f"many more on the second port: {n}, as the table has")
            c.write(FLUSH, 1 << 16 | 1 << Q)
            check((c.counts(), c.read(FLUSH)), (({P: 2}, 2), 1 << Q), "the second port's are forgotten")
            c.write(FLUSH, 1 << 16 | 0x3ff)
            check(c.counts(), ({}, 0), "all are")
            for p in range(10):
                for i in range(p + 1):
                    c.unicast(mac(16 * p + i), p)
            check(c.counts(), ({p: p + 1 for p in range(10)}, 55), "each of the ten ports has a count of its own")

    print(f"test_learned: {'ALL PASS' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
