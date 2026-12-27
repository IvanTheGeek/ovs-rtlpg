#!/usr/bin/env python3
"""test_interrupts.py - the four extra interrupts, 2 to 5, under rtlsim --control.

    tests/cpu/test_interrupts.py [--rtlsim build/rtlsim]

The RTL837x has no source for them, but software can set their flags
(RTLPlayground's doc/sched/hardware.md). As the DS80C320 has them:

- each has a flag in EXIF, an enable in EIE, a priority in EIP and a vector of
  its own; IE's EA is for them, too;
- of several, the one with the higher priority comes first, then the lower
  number, and a standard one of the same priority before them;
- one with the higher priority interrupts the handler of another, one with the
  same waits for it;
- a flag stays until software clears it, and until then the interrupt comes
  again;
- one ends a sleep.
"""
import sys
from program import RETI, check, main, movs, results, write
from rtlsim_ctl import Sim

VECTORS = {2: 0x43, 3: 0x4b, 4: 0x53, 5: 0x5b}
LOG = 0x40			# in the internal RAM: r0 goes along it
START = b"\x78" + bytes((LOG,))		# mov r0,#LOG
ALL = {2, 3, 4, 5}


def bits(which):
    return sum(1 << n - 2 for n in which)


def log(v):
    return b"\x76" + bytes((v,)) + b"\x08"		# mov @r0,#v; inc r0


def handlers(clear=True, more={}):
    """Each notes its number, clears its flag, and notes 0x80 more as it ends"""
    return {VECTORS[n]: b"\x02" + (0x200 + 0x20 * n).to_bytes(2, "big") for n in ALL}, \
           {0x200 + 0x20 * n: log(n) + more.get(n, b"") + (b"\x53\x91" + bytes((0xff ^ 0x10 << n - 2,)) if clear else b"") + log(0x80 | n) + RETI for n in ALL}


class Program(Sim):
    """Handlers, and a main program that sets the interrupts up and sleeps or not"""

    def __init__(self, rtlsim, image, setup, sleep=False, others=({}, {}), **kw):
        vectors, code = handlers(**kw)
        write(image, main(START + setup, sleep), {**vectors, **others[0]})
        with open(image, "r+b") as f:
            for at, c in (*code.items(), *others[1].items()):
                f.seek(2 + at)
                f.write(c)
        super().__init__(image, rtlsim=rtlsim, args=["--quiet"])

    def came(self, ms=1):
        """What the handlers noted"""
        self.run(ms)
        got = self.peek(f"i:{LOG:#x}", 16)
        return [b for b in got[:got.index(0) if 0 in got else 16]]


def raised(which):
    return movs(EXIF=bits(which) << 4)


def alone(rtlsim, image):
    got = []
    for n in sorted(ALL):
        with Program(rtlsim, image, movs(EIE=bits({n}), IE=0x80) + raised({n})) as s:
            got.append(s.came())
    check(got == [[n, 0x80 | n] for n in sorted(ALL)], f"each alone: once, at its own vector {got}")
    with Program(rtlsim, image, movs(EIE=bits(ALL - {3}), IE=0x80) + raised({3})) as s:
        check(s.came() == [], "one that isn't enabled: never")
    with Program(rtlsim, image, movs(EIE=bits(ALL)) + raised(ALL)) as s:
        got = s.came()
        s.poke("s:0xa8", [0x80])
        check(got == [] and len(s.came()) == 8, "all of them, while EA is off: none; and once it is on they come")
    with Program(rtlsim, image, movs(EIE=bits({4}), IE=0x80) + raised({4}), clear=False) as s:
        got = s.came(0.02)
        check(got[:6] == [4, 0x84] * 3, f"a flag that nobody clears: again and again {got[:6]}")


def order(rtlsim, image):
    def together(eip=set(), extra=b"", **kw):
        with Program(rtlsim, image, movs(EIE=bits(ALL), EIP=bits(eip)) + raised(ALL) + extra + movs(IE=0x80), **kw) as s:
            return s.came()
    got = together()
    check(got == [2, 0x82, 3, 0x83, 4, 0x84, 5, 0x85], f"all at once: by their numbers {got}")
    timer0 = {0x0b: b"\x02\x03\x00"}, {0x300: log(0x10) + log(0x90) + RETI}
    with Program(rtlsim, image, movs(EIE=bits(ALL)) + raised({2, 5}) + movs(TCON=0x20, IE=0x82), others=timer0) as s:
        got = s.came()
    check(got == [0x10, 0x90, 2, 0x82, 5, 0x85], f"with Timer 0's: that one first {got}")
    got = together({4})
    check(got == [4, 0x84, 2, 0x82, 3, 0x83, 5, 0x85], f"with a higher priority for 4: that one first {got}")

    def within(eip):
        """3 is raised in the handler of 2"""
        with Program(rtlsim, image, movs(EIE=bits(ALL), EIP=bits(eip)) + raised({2}) + movs(IE=0x80), more={2: b"\x43\x91\x20\x00\x00"}) as s:
            return s.came()
    got = within({3}), within(set())
    check(got == ([2, 3, 0x83, 0x82], [2, 0x82, 3, 0x83]), f"3 raised in the handler of 2: it interrupts that if its priority is higher, else it waits {got}")


def asleep(rtlsim, image):
    for what, setup in (("no timer running", b""), ("Timer 2 running", movs(T2CON=4))):
        with Program(rtlsim, image, movs(EIE=bits(ALL), IE=0x80) + setup, sleep=True) as s:
            s.run(1)
            s.poke("s:0x91", [0x20])
            got = s.came()
            check(got == [3, 0x83] and s.peek("s:0x87", 1)[0] & 1, f"raised while the processor sleeps, {what}: it wakes for it, and sleeps again {got}")


if __name__ == "__main__":
    sys.exit(results("test_interrupts", alone, order, asleep))
