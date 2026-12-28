#!/usr/bin/env python3
"""test_uart.py - what is typed comes in as fast as the serial line has it, and no faster.

    tests/uart/test_uart.py [--rtlsim build/rtlsim]

Without --control, rtlsim takes what the firmware's UART receives from stdin.
Here a small 8051 program reads 64 characters and then stops, which ends
rtlsim: the machine cycles it says it ran show how fast they came. A character
is 10 bits, at 115200 baud until the program has set the rate. The input is a
file, which is there when rtlsim starts: into a pipe it can come later, and the
wait would count.
"""
import argparse, os, re, subprocess, sys, tempfile

N, WAIT = 64, 19		# characters; and what the slow program does after each: 19 * 256 djnz of 3 cycles
SCON = "75 98 50"		# mov SCON,#0x50: mode 1, reception on
T2 = "75 cb ff 75 ca f0 75 c8 34"	# RCAP2 = 0xfff0, T2CON = RCLK | TCLK | TR2: a bit is 16 overflows of 8 cycles
READ = "30 98 fd c2 98"		# jnb RI,.; clr RI
SLOW = f"7e {WAIT:02x} 7d 00 dd fe de fa"	# mov R6,#WAIT; mov R5,#0; djnz R5,.; djnz R6,the mov R5
failures = 0


def main():
    global failures
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-uart-") as d:
        typed = os.path.join(d, "typed")
        with open(typed, "wb") as f:
            f.write(b"x" * N)
        for name, setup, work, want in (("115200 baud, before a rate is set", "", "", 2713), ("Timer 2 at 244 kbaud", T2, "", 1280),
                                        ("a program that takes longer than a character: none is lost", "", SLOW, WAIT * 256 * 3)):
            body = bytes.fromhex(READ + work)
            image = os.path.join(d, "uart.bin")
            with open(image, "wb") as f:		# the size byte, then mov R7,#N; the loop; djnz R7,back; sjmp .
                f.write(b"\x00\x40" + bytes.fromhex(SCON + setup) + bytes((0x7f, N)) + body + bytes((0xdf, 256 - len(body) - 2)) + b"\x80\xfe")
            with open(typed, "rb") as f:
                p = subprocess.run([a.rtlsim, "--image", image, "--cycles", "2000000", "--stats"], stdin=f, capture_output=True)
            ran = re.search(rb"(\d+) machine cycles", p.stderr)
            each = int(ran[1]) / N if ran and p.returncode == 0 else 0	# 2: it still waits for characters
            ok = want <= each < 1.12 * want		# rtlsim looks for one every 256 cycles
            print(("PASS  " if ok else "FAIL  ") + f"{name}: {each:.0f} machine cycles a character, {want} on the line")
            failures += not ok
    print("test_uart: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
