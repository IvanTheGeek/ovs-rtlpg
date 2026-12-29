#!/usr/bin/env python3
"""test_uart.py - what is typed comes in as fast as the serial line has it, and no faster.

    tests/uart/test_uart.py [--rtlsim build/rtlsim]

Without --control, rtlsim takes what the firmware's UART receives from stdin.
Here a small 8051 program reads 64 characters and then stops, which ends
rtlsim: the machine cycles it says it ran show how fast they came. A character
is 10 bits, at 115200 baud until the program has set the rate. The input is a
file, which is there when rtlsim starts: into a pipe it can come later, and the
wait would count.

Another program prints a prompt, and listens a while after it, but sooner than
an answer can come in. RTLPlayground's compact-layout does so: until 8 µs after
its prompt it drops what is typed. The answer to each prompt has to get there.
"""
import argparse, os, re, subprocess, sys, tempfile, threading

N, WAIT = 64, 19		# characters; and what the slow program does after each: 19 * 256 djnz of 3 cycles
SCON = "75 98 50"		# mov SCON,#0x50: mode 1, reception on
T2 = "75 cb ff 75 ca f0 75 c8 34"	# RCAP2 = 0xfff0, T2CON = RCLK | TCLK | TR2: a bit is 16 overflows of 8 cycles
READ = "30 98 fd c2 98"		# jnb RI,.; clr RI
SLOW = f"7e {WAIT:02x} 7d 00 dd fe de fa"	# mov R6,#WAIT; mov R5,#0; djnz R5,.; djnz R6,the mov R5
SLOWEST = "75 cb 00 75 ca 00 75 c8 34"	# as T2, with RCAP2 = 0: 5.2 M cycles a character
ASK = "7c 28 12 00 2d 75 99 3e 7c 14 12 00 2d"	# R4 = 40, lcall pause; SBUF = '>'; R4 = 20, lcall pause: 4.0 M cycles
LISTEN = "20 98 0a 30 98 fd c2 98 85 99 99 80 e6"	# jb RI,early; jnb RI,.; clr RI; mov SBUF,SBUF; sjmp ASK
EARLY = "c2 98 75 99 21 80 df"		# clr RI; SBUF = '!'; sjmp ASK
PAUSE = "7e 00 7d 00 dd fe de fa dc f6 22"	# at 0x2d: R4 times 256 times 256 djnz R5 of 3 cycles; ret
failures = 0


def answers(rtlsim, image):
    """What the second program says to the answers a, b and c to its prompts: each back, or ! for one that it wouldn't have heard"""
    with open(image, "wb") as f:
        f.write(b"\x00\x40" + bytes.fromhex(SCON + SLOWEST + ASK + LISTEN + EARLY + PAUSE))
    with subprocess.Popen([rtlsim, "--image", image, "--cycles", "0", "--quiet"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as p:
        end = threading.Timer(60, p.kill)		# for one that says nothing more
        end.start()
        said = b""
        for c in (b"a", b"b", b"c"):
            p.stdout.read(1)
            p.stdin.write(c)
            said += p.stdout.read(1)
        end.cancel()
        p.kill()
    return said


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
        said = answers(a.rtlsim, image)
        print(("PASS  " if said == b"abc" else "FAIL  ")
              + f"a program that listens 3/4 of a character after its prompt gets the answers to three: abc, it says {said.decode()}")
        failures += said != b"abc"
    print("test_uart: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
