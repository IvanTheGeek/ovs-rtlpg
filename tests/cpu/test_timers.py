#!/usr/bin/env python3
"""test_timers.py - the processor's timers to the cycle, asleep and awake, under rtlsim --control.

    tests/cpu/test_timers.py [--rtlsim build/rtlsim]

As any 8052's manual has them, with the DW8051's clock select (CKCON):

- Timer 0 and 1: 13 bits, 16 bits, 8 bits with a reload, and Timer 0 split in
  two, of which the upper half has Timer 1's interrupt; Timer 2: 16 bits with
  a reload. Each at clk/12 and clk/4. The interrupts are exactly one period
  apart while the processor sleeps, and one or two instructions more or less
  while it doesn't; and the first one comes at the same time either way;
- with no timer running, a sleep ends with a link change or a byte received;
- a character of the UART takes 10 bits at the rate that Timer 1 or Timer 2
  makes;
- code in the bank window takes RTLSIM_BANK_X16 sixteenths of its cycles.
"""
import os, sys
from program import NOP, RETI, check, main, movs, results, write
from rtlsim_ctl import Sim

CLR_TF2, CLR_TI = b"\xc2\xcf", b"\xc2\x99"
T0, T1, T2, UART = 0x0b, 0x1b, 0x2b, 0x23		# vectors
TIMERS = [	# name, vector, setup, counts, its clock's bit in CKCON
    ("Timer 0, 13 bits", T0, dict(TMOD=0x00, TCON=0x10, IE=0x82), 0x2000, 3),
    ("Timer 0, 16 bits", T0, dict(TMOD=0x01, TCON=0x10, IE=0x82), 0x10000, 3),
    ("Timer 0, 8 bits reloaded", T0, dict(TMOD=0x02, TH0=0x38, TCON=0x10, IE=0x82), 200, 3),
    ("Timer 0 split, lower half", T0, dict(TMOD=0x03, TCON=0x10, IE=0x82), 0x100, 3),
    ("Timer 0 split, upper half", T1, dict(TMOD=0x03, TCON=0x40, IE=0x88), 0x100, 3),
    ("Timer 1, 13 bits", T1, dict(TMOD=0x00, TCON=0x40, IE=0x88), 0x2000, 4),
    ("Timer 1, 16 bits", T1, dict(TMOD=0x10, TCON=0x40, IE=0x88), 0x10000, 4),
    ("Timer 1, 8 bits reloaded", T1, dict(TMOD=0x20, TH1=0x38, TCON=0x40, IE=0x88), 200, 4),
    ("Timer 2, 16 bits reloaded", T2, dict(RCAP2L=0x78, RCAP2H=0xec, TL2=0x78, TH2=0xec, T2CON=4, IE=0xa0), 5000, 5)]


def hits(rtlsim, image, at, n):
    """When the program first gets to an address, and the machine cycles between that and the next n times"""
    with Sim(image, rtlsim=rtlsim, args=["--quiet"]) as s:
        t = []
        for _ in range(n + 1):
            if s.run_until_pc(f"{at:#x}", 20) is None:
                return 0, []
            t.append(s.time()[0])
    return t[0], [b - a for a, b in zip(t, t[1:])]


def periods(rtlsim, image):
    for name, vector, setup, counts, bit in TIMERS:
        got, first = {}, {}
        for clk in (12, 4):
            for sleep in (True, False):
                write(image, main(movs(CKCON=(clk == 4) << bit, **setup), sleep),
                      {vector: NOP + (CLR_TF2 if vector == T2 else b"") + RETI})
                first[clk, sleep], got[clk, sleep] = hits(rtlsim, image, vector + 1, 6)
        want = {12: 3 * counts, 4: counts}
        check(all(got[c, True] == [want[c]] * 6 for c in want),
              f"{name}, asleep: every {want[12]} cycles, and {want[4]} {[sorted(set(got[c, True])) for c in want]}")
        check(all(abs(first[c, True] - first[c, False]) <= 5 for c in want),
              f"{name}: the first one at the same time {[(first[c, True], first[c, False]) for c in want]}")
        near = lambda c, gaps: len(gaps) == 6 and all(abs(g - want[c]) <= 5 for g in gaps) and abs(sum(gaps) - 6 * want[c]) <= 5
        check(all(near(c, got[c, False]) for c in want),
              f"{name}, awake: the same, to an instruction {[sorted(set(got[c, False])) for c in want]}")


def unwatched(rtlsim, image):
    """Timer 0 reloads every 200 cycles, 75 times in each of the sleeps that Timer 2 ends after 15003"""
    write(image, main(movs(CKCON=0x08, TMOD=0x02, TH0=0x38, TL0=0x38, RCAP2L=0x77, RCAP2H=0xec, TL2=0x77, TH2=0xec, T2CON=4, TCON=0x10, IE=0xa0)),
          {T2: NOP + CLR_TF2 + RETI})
    with Sim(image, rtlsim=rtlsim, args=["--quiet"]) as s:
        count, out = [], []
        for _ in range(6):
            s.run_until_pc(f"{T2 + 1:#x}", 20)
            count.append(s.peek("s:0x8a", 1)[0])
            out.append(s.peek("s:0x88", 1)[0] & 0x20)
    check(all(out) and [(b - a) % 200 for a, b in zip(count, count[1:])] == [3] * 5,
          f"Timer 0 reloaded in a sleep that Timer 2 ends: it has run out, and its count is right {count}")


def woken(rtlsim, image):
    write(image, main(movs(TCON=0x01, SCON=0x50, IE=0x91)), {0x03: NOP + RETI, UART: NOP + b"\xc2\x98" + RETI})	# INT0 by its edge; clr RI
    with Sim(image, rtlsim=rtlsim, args=["--quiet"]) as s:
        check(s.run_until_pc("0x4", 50) is None, "no timer, nothing happens: it sleeps on")
        s.link(4)
        check(s.run_until_pc("0x4", 1) is not None, "a link change wakes it")
        s.run(1)
        s.uart_write("x")
        check(s.run_until_pc(f"{UART + 1:#x}", 1) is not None, "and so does a byte that it receives")


def characters(rtlsim, image):
    def took(**baud):
        write(image, main(movs(SCON=0x50, **baud, IE=0x90, SBUF=0x2e)), {UART: NOP + b"\x02\x02\x00"})		# ljmp to the handler
        with open(image, "r+b") as f:
            f.seek(2 + 0x200)
            f.write(CLR_TI + b"\x75\x99\x2e" + RETI)
        _, got = hits(rtlsim, image, UART + 1, 4)
        return got[0] if len(set(got)) == 1 else got
    one = took(TMOD=0x20, CKCON=0x10, PCON=0x80, TH1=0xef, TCON=0x40)		# RTLPlayground's: 17 counts, clk/4, SMOD
    check(one - 2720 in range(20), f"a character at Timer 1's rate, 17 counts: 10 bits of 16 times 17 cycles, and the handler's few ({one})")
    check(took(TMOD=0x20, CKCON=0x10, PCON=0, TH1=0xef, TCON=0x40) == one + 2720, "without SMOD: twice that")
    check(took(TMOD=0x20, PCON=0x80, TH1=0xef, TCON=0x40) == one + 2 * 2720, "at clk/12: three times")
    two = [took(RCAP2L=0x100 - n, RCAP2H=0xff, T2CON=0x34) for n in (34, 68)]
    check(two == [one, one + 2720], f"at Timer 2's, 34 counts of two a cycle: the same, and with 68 twice that {two}")


def banked(rtlsim, image):
    loop = b"\x7a\x00" + b"\x7b\x00" + b"\xdb\xfe" + b"\xda\xfa" + NOP + b"\x02\x40\x00"	# r2, r3: 65536 times round; nop; ljmp to the start
    took = {}
    for x16 in ("16", "24", "32"):
        write(image, movs(PSBANK=1) + b"\x02\x40\x00", {})		# bank 1 is the flash from 0x4000 on
        with open(image, "r+b") as f:
            f.seek(0x4000)
            f.write(loop)
        os.environ["RTLSIM_BANK_X16"] = x16
        took[x16] = hits(rtlsim, image, 0x4008, 1)[1]
        del os.environ["RTLSIM_BANK_X16"]
    a = took["16"][0] if took["16"] else 0
    check(a and abs(took["24"][0] - 1.5 * a) < 2 and abs(took["32"][0] - 2 * a) < 2,
          f"code in the bank window: with 24 sixteenths half as long again, with 32 twice as long {took}")


if __name__ == "__main__":
    sys.exit(results("test_timers", periods, unwatched, woken, characters, banked))
