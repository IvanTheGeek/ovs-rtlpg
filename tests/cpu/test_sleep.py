#!/usr/bin/env python3
"""test_sleep.py - the timers keep time while the processor sleeps (src/cpu/rtl837x_cpu.cpp, idle_skip()).

    tests/cpu/test_sleep.py [--rtlsim build/rtlsim]

rtlsim jumps over a sleep instead of counting its cycles. In a program that
sleeps, and sends a byte at each interrupt of a timer, the timer has to tick
as often as its period fits into the cycles that ran:

- Timer 2 as RTLPlayground's 200 Hz tick: at clk/12, so it counts every third
  cycle. On an RTL8373 it ran 60.0279 s in 60.027 s of wall clock
  (RTLPlayground's doc/sched/hardware.md);
- each of the three timers, at clk/12 and at clk/4;
- Timer 2 without an interrupt of its own, while Timer 0 does the waking.

In an ordinary run: under --control the time is kept in another way, exactly
(exact_time in rtl837x_cpu.h), and test_timers.py is for that.
"""
import re, subprocess, sys
from program import RETI, check, main, movs, results, write

SEND = b"\x75\x99\x2e"			# mov SBUF,#'.'
CLR_TF2 = b"\xc2\xcf"
IF_TF2 = b"\x10\xcf\x01" + RETI		# jbc TF2, past the reti


def timer2(reload):
    return dict(RCAP2L=reload, RCAP2H=reload >> 8, TL2=reload, TH2=reload >> 8, T2CON=4)


def ticks(rtlsim, image, cycles):
    """How many bytes came, and in how many cycles"""
    r = subprocess.run([rtlsim, "--image", image, "--cycles", str(cycles), "--no-realtime", "--quiet", "--stats"], stdin=subprocess.DEVNULL, capture_output=True)
    return r.stdout.count(b"."), int(re.search(rb"rtlsim: (\d+) machine cycles", r.stderr)[1])


def tick(rtlsim, image):
    period = 3 * 52083			# 125 MHz / 12 / 200
    write(image, main(movs(**timer2(0x10000 - 52083), IE=0xa0)), {0x2b: CLR_TF2 + SEND + RETI})
    n, ran = ticks(rtlsim, image, 312_500_000)
    check(abs(n - ran / period) <= 1, f"RTLPlayground's tick, 10 s: {n} of {ran / period:.0f}")


def timers(rtlsim, image):
    for name, vector, setup, enable, t_m in (
            ("Timer 0", 0x0b, dict(TMOD=0x02, TH0=0x38, TCON=0x10), 0x82, 3),
            ("Timer 0's upper half", 0x1b, dict(TMOD=0x03, TCON=0x40), 0x88, 3),		# split in two
            ("Timer 1", 0x1b, dict(TMOD=0x20, TH1=0x38, TCON=0x40), 0x88, 4),
            ("Timer 2", 0x2b, timer2(0x10000 - 200), 0xa0, 5)):
        counts = 256 if setup.get("TMOD") == 0x03 else 200
        for clk in (12, 4):
            period = counts * clk // 4
            write(image, main(movs(CKCON=(clk == 4) << t_m, **setup, IE=enable)), {vector: (CLR_TF2 if vector == 0x2b else b"") + SEND + RETI})
            n, ran = ticks(rtlsim, image, 20_000_000)
            check(abs(n - ran / period) <= 1, f"{name} at clk/{clk}, every {counts} counts: {n} of {ran / period:.0f}")


def polled(rtlsim, image):
    write(image, main(movs(TMOD=0x02, TH0=0, TCON=0x10, **timer2(0x10000 - 1000), IE=0x82)), {0x0b: IF_TF2 + SEND + RETI})
    n, ran = ticks(rtlsim, image, 20_000_000)
    check(abs(n - ran / 3000) <= 1, f"Timer 2 without an interrupt, looked at in Timer 0's: {n} of {ran / 3000:.0f}")


if __name__ == "__main__":
    sys.exit(results("test_sleep", tick, timers, polled))
