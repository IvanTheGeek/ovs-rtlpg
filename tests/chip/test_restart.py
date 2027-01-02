#!/usr/bin/env python3
"""test_restart.py - what a chip reset leaves behind (chip_reset(), src/sys/system.cpp), without a firmware.

    tests/chip/test_restart.py [--rtlsim build/rtlsim]

The test is the firmware: it reads and writes the switch core's registers
through the SFRs (src/sys/switch_core.h), and the image only idles. After a
chip reset:
- every register is as it was at the start, those with a first value of their
  own and those that nothing models too;
- no VLAN, address or multicast group is left, and a table command that was
  under way is gone;
- the registers of a copper port's PHY are as before the settings, whatever
  they say, and the port's link, the SerDes' registers and xdata as before the
  reset. tests/phy/test_reset.py has more on the PHYs;
- the pins to a PoE controller are let go, so that the controller hears the
  next command, whatever the reset cut off;
- it all works again: a frame teaches the switch its sender.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

P = 4				# a copper port, physical
TBL_CTRL, METHOD, IN, LINKS = 0x5cac, 0x5cb0, (0x5cb8, 0x5cbc, 0x5cc0), 0x63e8
# what a firmware sets: a port's longest frame, the mirror and the ports it copies, a storm limit's meter, a trunk
# group's members and hash, the port states, loop detection, how fast addresses age (which nothing models) ...
SETTINGS = {0x1250 + (P << 8): 5000, 0x6048: 7, 0x604c: 0x100010, 0x5cf0: 100, 0x54e4: 1 << P, 0x4f38: 0x30, 0x4f48: 0x7e,
            0x5310: 0xff3ff, 0x106c: 0x25, 0x5354: 0x123, 0x1c34: 0x1000ff, 0x50c0 + 4 * P: 0x3ff}
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Chip(Sim):
    def __init__(self, rtlsim, **more):
        self.files = tempfile.TemporaryDirectory(prefix="rtlsim-restart-")
        image = os.path.join(self.files.name, "loop.bin")
        with open(image, "wb") as f:
            f.write(b"\x00\x40" + b"\x00\x80\xfd")		# the header; nop, sjmp to the nop
        super().__init__(image, rtlsim=rtlsim, args=["--quiet"], **more)

    def close(self):
        super().close()
        self.files.cleanup()

    def sfr(self, *writes):
        for s, v in writes:
            self.poke(f"s:{s:#x}", [v])

    def write(self, addr, val):
        self.sfr(*zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))

    def read(self, addr):
        self.sfr(*zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
        return int.from_bytes(b"".join(self.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

    def phy(self, port, mmd, reg, val):
        self.sfr((0xc2, reg >> 8), (0xc3, reg & 255), (0xc4, mmd << 3), (0xc5, 1 << port), (0xa6, val >> 8), (0xa7, val & 255), (0xa0, 11))

    def serdes(self, sds, page, reg, val):
        self.sfr((0x93, reg), (0x94, page << 1 | sds), (0xa6, val >> 8), (0xa7, val & 255), (0xa0, 7))

    def entry(self, *words, index=None):
        """An entry for the L2 table, where its key belongs or at an index"""
        for r, v in ((METHOD, 0 if index is None else 2 << 14), *zip(IN, words), (TBL_CTRL, (index or 0) << 16 | 4 << 8 | 3)):
            self.write(r, v)

    def vlan(self, vid, word):
        self.write(IN[0], word)
        self.write(TBL_CTRL, vid << 16 | 3 << 8 | 3)

    def registers(self):
        """The switch's registers, the PHYs' and the SerDes'"""
        lines = self.block("reg dump")
        return [[l for l in lines if l[0] == kind] for kind in "rps"]

    def tables(self):
        return self.block("table dump vlan"), self.block("table dump l2")

    def teach(self, last):
        self.nic_inject(P, b"\xff" * 6 + bytes([2, 0, 0, 0, 0, last]) + b"\x08\x00" + bytes(46))


def settings(rtlsim):
    with Chip(rtlsim) as c:
        start, empty = c.registers()[0], c.tables()
        c.link(P)
        linked = c.registers()[1]
        for again in ("", ", a second time"):
            for r, v in SETTINGS.items():
                c.write(r, v)
            for vid in (1, 10, 4094):
                c.vlan(vid, 0x02000000 | 1 << P)
            c.teach(1)								# learned
            c.entry(0x00000002, 1 << 29 | 1 << 16 | 0x0200, 1 << 16 | 1)		# 02:00:00:00:00:02, static
            c.entry(0, 1 << 28 | 0xf << 24 | 0x010203, 1)				# the group 239.1.2.3
            for i in (0, 4095):		# the table's ends
                c.entry(0x00000100 + i, 1 << 29 | 1 << 16 | 0x0200, 1 << 16 | 1, index=i)
            for mmd, reg in ((7, 0x20), (30, 0x141)):		# one that has a first value, and one that nothing models
                c.phy(P, mmd, reg, 0x0123)
            c.serdes(1, 6, 2, 0x4567)
            c.poke("x:0x2000", b"kept")
            (set_, phys, serdes), (vlans, l2) = c.registers(), c.tables()
            missing = [f"{r:04x}" for r, v in SETTINGS.items() if f"r {r:04x} {v:08x}" not in set_]
            up = c.read(LINKS)
            check(not missing and len(vlans) == 3 and len(l2) == 5 and len({*phys} - {*linked}) == 2 and len(serdes) == 1 and up == 1 << 16 + P,
                  f"set{again}: {len(SETTINGS)} registers, 2 of a PHY, 1 of a SerDes, 3 VLANs, 5 entries in the L2 table, a link {missing or ''}")
            c.reset()
            now, now_phys, still = c.registers()
            left = [l for l in now if l not in start] + [f"not {l}" for l in start if l not in now]
            check(not left, f"a chip reset: every register as at the start {left or ''}")
            check(c.tables() == empty == ([], []), f"no VLAN, address or group {c.tables()}")
            left = [l for l in now_phys if l not in linked] + [f"not {l}" for l in linked if l not in now_phys]
            check(not left, f"the PHYs' registers as before the settings {left or ''}")
            check(still == serdes and c.peek("x:0x2000", 4) == b"kept" and c.read(LINKS) == up, "the SerDes' registers, xdata and the link as before the reset")
        c.teach(3)
        check(len(c.tables()[1]) == 1, "a frame then: its sender is learned")


def table_busy(rtlsim):
    with Chip(rtlsim) as c:
        c.cmd("reg busy 5cac 1 3")
        c.vlan(20, 0x02000001)
        check(c.read(TBL_CTRL) & 1 == 1 and c.tables()[0] == [], "a table command that takes its time is under way")
        c.reset()
        busy = [c.read(TBL_CTRL) & 1 for _ in range(5)]
        check(busy == [0] * 5 and c.tables()[0] == [], f"a chip reset: it is gone, and has done nothing {busy}")


def poe(rtlsim):
    """The controller is at 0x20, its data on pin 47 and its clock on pin 46 (OUTPUT 0x40, DIRECTION 0x50, INPUT 0x48)"""
    with Chip(rtlsim, board=os.path.join(HERE, "../../boards/poe_2g040210gsm.json")) as c:
        def lines(scl, sda):		# open drain: an output pulls its line low
            c.write(0x50, (not scl) << 14 | (not sda) << 15)

        def send(bits):
            for b in bits:
                lines(0, b)
                lines(1, b)
            lines(0, bits[-1])

        def answers():
            lines(1, 0)			# START
            send([0, 1, 0, 0, 0, 0, 0, 0])	# 0x20, a write
            lines(0, 1)
            lines(1, 1)
            return not c.read(0x48) >> 15 & 1

        check(answers(), "a PoE controller answers to its address")
        lines(0, 0)
        lines(1, 0)
        lines(1, 1)			# STOP
        lines(1, 0)
        send([0, 1, 0])			# ... and with this cut off
        c.reset()
        check(c.read(0x48) >> 14 & 3 == 3, "a chip reset: both lines are up")
        check(answers(), "... and it answers again")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    for t in (settings, table_busy, poe):
        t(a.rtlsim)
    print("test_restart: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
