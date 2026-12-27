#!/usr/bin/env python3
"""test_flash.py - the flash chip behind its controller (src/sys/flashctl.h), without a firmware.

    tests/chip/test_flash.py [--rtlsim build/rtlsim]

The commands that any SPI NOR's datasheet has, sent as RTLPlayground's
rtl837x_flash.c sends them:

- a program or an erase needs a write enable, which it uses up, and a write
  disable takes back;
- a program clears bits and sets none, and goes round within its 256-byte
  page: rtlsim's checks list one that did;
- an erase takes its 4 or 64 KB and nothing beside, and until it is done the
  chip is busy;
- the power cut in the middle of a program or an erase: its first part is
  done, the rest is as it was (sys/flashctl.h), and --flash-ops has a line;
- the unique ID, and the security registers, from a file.
"""
import os, sys, tempfile
from chip import Chip, check, results

WRITE_ENABLE, WRITE_DISABLE, STATUS, PROGRAM, ERASE_4K, ERASE_64K, UNIQUE_ID, SECURITY = 0x06, 0x04, 0x05, 0x02, 0x20, 0xd8, 0x4b, 0x48
BUSY, WEL = 1, 2
BLOCK = 0x60000			# the default board's chip has 512 KB, erased but for the image


class Flash(Chip):
    def go(self, tconf, addr=0):
        self.sfr((0x9e, tconf), (0xab, addr >> 16), (0xaa, addr >> 8 & 0xff), (0xa9, addr & 0xff), (0x80, 4))
        self.run(0.02)		# the transfer

    def get(self, cmd, n, addr=None):
        """A read command: its n bytes"""
        self.sfr((0xb1, cmd))
        self.go(n | (0x10 if addr is None else 0), addr or 0)
        return b"".join(self.peek(f"s:{0xac + i:#x}", 1) for i in range(n))

    def status(self):
        return self.get(STATUS, 1)[0] & (BUSY | WEL)

    def put(self, cmd, addr=None, data=b"", enable=True):
        """A write command, and what the status is right after it"""
        if enable:
            self.put(WRITE_ENABLE, enable=False)
        self.sfr((0xb2, cmd), *((0xac + i, b) for i, b in enumerate(data)))
        self.go(8 | len(data) | (0x10 if addr is None else 0), addr or 0)
        return self.status()

    def done(self):
        """How long the chip stays busy, in ms, to the next half"""
        ms = 0
        while self.status() & BUSY and ms < 1000:
            self.run(0.5)
            ms += 0.5
        return ms

    def bytes(self, addr, n):
        return bytes.fromhex(self.cmd(f"flash read {addr:#x} {n}"))

    def fill(self, addr, n, step):
        """A 0x00 at every step-th byte"""
        for a in range(addr, addr + n, step):
            self.put(PROGRAM, a, b"\0")
            self.run(0.1)


def programs(rtlsim):
    with Flash(rtlsim) as c:
        got = c.status(), c.put(WRITE_ENABLE, enable=False), c.put(WRITE_DISABLE, enable=False)
        check(got == (0, WEL, 0), f"the write enable's bit in the status: clear, set, and clear again after a write disable {got}")
        c.put(PROGRAM, BLOCK, b"\1\2\3\4", enable=False)
        check(c.bytes(BLOCK, 4) == b"\xff" * 4 and c.status() == 0, "a program without a write enable does nothing")
        got = c.put(PROGRAM, BLOCK, b"\1\2\3\4")
        c.done()
        check(got & BUSY and c.status() == 0 and c.bytes(BLOCK, 8) == b"\1\2\3\4" + b"\xff" * 4, "with one it does, is busy meanwhile, and uses it up")
        c.put(PROGRAM, BLOCK, b"\x0f\xf0\xff\0")
        c.done()
        check(c.bytes(BLOCK, 4) == b"\1\0\3\0", f"over that another: bits are cleared, none set ({c.bytes(BLOCK, 4).hex()})")
        before = [x for x in c.checks() if x[1] == "flash-page"]
        c.put(PROGRAM, BLOCK + 0x1fe, b"\x11\x22\x33\x44")
        c.done()
        found = [x[2] for x in c.checks() if x[1] == "flash-page"]
        got = c.bytes(BLOCK + 0x1fe, 2), c.bytes(BLOCK + 0x100, 3), c.bytes(BLOCK + 0x200, 2)
        check(got == (b"\x11\x22", b"\x33\x44\xff", b"\xff\xff"), "4 bytes, 2 before the page's end: the other 2 are at its start, not in the next page")
        check(not before and len(found) == 1 and f"{BLOCK + 0x1fe:06x}" in found[0], f"and checks lists it {found}")


def erases(rtlsim):
    with Flash(rtlsim) as c:
        c.fill(BLOCK - 0x1000, 0x12000, 0x800)		# from a sector before the 64 KB to one after
        zeros = lambda a, n: c.bytes(a, n).count(0)
        c.put(ERASE_4K, BLOCK + 0x2345, enable=False)
        check(zeros(BLOCK + 0x2000, 0x1000) == 2, "an erase without a write enable does nothing")
        got, ms = c.put(ERASE_4K, BLOCK + 0x2345), c.done()
        check(got & BUSY and 20 < ms < 60 and zeros(BLOCK + 0x2000, 0x1000) == 0 and zeros(BLOCK, 0x10000) == 30,
              f"4 KB erased, by an address inside them: these and nothing beside, in {ms} ms")
        got, ms = c.put(ERASE_64K, BLOCK + 0x2345), c.done()
        check(got & BUSY and 100 < ms < 200 and zeros(BLOCK, 0x10000) == 0 and c.status() == 0, f"64 KB erased, by an address inside them, in {ms} ms")
        check(zeros(BLOCK - 0x1000, 0x1000) == 2 and zeros(BLOCK + 0x10000, 0x1000) == 2, "and the 4 KB before and after them are as they were")


def power_cuts(rtlsim):
    with tempfile.TemporaryDirectory(prefix="rtlsim-chip-") as d:
        ops = os.path.join(d, "ops")
        with Flash(rtlsim, args=["--flash-ops", ops]) as c:
            c.fill(BLOCK, 0x10000, 0x800)
            c.put(ERASE_64K, BLOCK)
            c.run(75)
            c.cmd("powercut")
            got = [a for a in range(0, 0x10000, 0x800) if c.bytes(BLOCK + a, 1) == b"\0"]
            check(got and got == list(range(got[0], 0x10000, 0x800)) and 0x6000 < got[0] < 0xa000,
                  f"the power cut half way through 64 KB: erased up to there, and the rest as it was (from {got[0] if got else 0:#x} on)")
            check(c.status() == 0, "the chip is ready again, without a write enable")
            c.put(WRITE_ENABLE, enable=False)
            c.sfr((0xb2, PROGRAM), *((0xac + i, 0) for i in range(4)), (0x9e, 12), (0xab, 7), (0xaa, 0), (0xa9, 0), (0x80, 4))
            c.run(0.012)			# of the 22.5 us that 4 bytes take
            c.cmd("powercut")
            got = c.bytes(0x70000, 8)
            check(got in (b"\0" * n + b"\xff" * (8 - n) for n in (1, 2, 3)), f"in the middle of a write: its first bytes are there, the others still erased ({got.hex()})")
        with open(ops) as f:
            log = f.read().splitlines()
        cut = [l for l in log if l.startswith("cut")]
        check([(l[:12], l[l.index(" of "):]) for l in cut] == [(f"cut B {BLOCK:06x}", " of 65536 bytes done"), ("cut P 070000", " of 4 bytes done")],
              f"--flash-ops has both {cut}")


def identity(rtlsim):
    with tempfile.TemporaryDirectory(prefix="rtlsim-chip-") as d:
        secreg = os.path.join(d, "secreg")
        with open(secreg, "wb") as f:
            f.write(bytes(range(0x40, 0x4a)))
        with Flash(rtlsim, args=["--flash-secreg", secreg]) as c:
            got = c.get(UNIQUE_ID, 4, 0), c.get(UNIQUE_ID, 4, 0)
            check(got[0] == got[1] != b"\xff" * 4, f"the unique ID: the same each time ({got[0].hex()})")
            got = c.get(SECURITY, 4, 0), c.get(SECURITY, 4, 8)
            check(got == (b"\x40\x41\x42\x43", b"\x48\x49\xff\xff"),
                  f"the security registers: the file's bytes, and erased after them ({got[0].hex()}, {got[1].hex()})")


if __name__ == "__main__":
    sys.exit(results("test_flash", programs, erases, power_cuts, identity))
