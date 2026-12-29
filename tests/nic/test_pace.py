#!/usr/bin/env python3
"""test_pace.py - rtlsim --nic keeps the firmware to real time in a flood too.

    tests/nic/test_pace.py [--rtlsim build/rtlsim]

The image prints a dot every 6.4 ms of firmware time and never looks at a
frame. Once a peer is on the --nic socket, the firmware's clock follows the
wall clock. 10,000 frames or more, each sent when rtlsim has read the one before,
so that every one wakes it, mustn't buy the firmware more time than has passed.
(A slice of 100 µs for each would be a second.) However busy the machine is,
the firmware may lag, but never lead.
"""
import argparse, fcntl, os, select, socket, subprocess, sys, tempfile, termios, time
HERE = os.path.dirname(os.path.abspath(__file__))

# the header; mov r2,#1; mov r3,#0; mov r4,#0; djnz r4,.; djnz r3,-6; djnz r2,-10; mov SBUF,#'.'; sjmp to the start
IMAGE = b"\x00\x40" + bytes.fromhex("7a01 7b00 7c00 dcfe dbfa daf6 75992e 80ef")
FRAMES, CYCLES_PER_S = 10000, 31250000
CATCH_UP = 0.1			# seconds the firmware may have been behind, and make up (main.cpp)
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def connect(path):
    for _ in range(1000):
        try:
            s = socket.socket(socket.AF_UNIX)
            s.connect(path)
            return s
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.01)
    raise RuntimeError("rtlsim doesn't listen")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-pace-") as d:
        image, path = os.path.join(d, "dots.bin"), os.path.join(d, "nic.sock")
        with open(image, "wb") as f:
            f.write(IMAGE)
        rate = subprocess.run([a.rtlsim, "--image", image, "--cycles", str(CYCLES_PER_S), "--quiet"],
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE).stdout.count(b".")
        p = subprocess.Popen([a.rtlsim, "--image", image, "--cycles", "0", "--quiet", "--nic", path, "--nic-port", "4"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
        try:
            s = connect(path)
            frame = b"\xff" * 6 + bytes.fromhex("020000000001 88b5") + bytes(46)

            def send(frames):
                for _ in range(frames):
                    s.sendall(len(frame).to_bytes(4, "big") + frame)
                    while fcntl.ioctl(s, termios.TIOCOUTQ, bytes(4)) != bytes(4):
                        pass

            def said():
                """How many dots there are since the last time"""
                return os.read(p.stdout.fileno(), 1 << 20).count(b".") if select.select([p.stdout], [], [], 0)[0] else 0
            send(1)		# rtlsim knows of the peer
            start, sent = time.monotonic(), 0
            said()
            while sent < FRAMES or time.monotonic() < start + 5 * CATCH_UP:		# or that hides a small lead
                send(100)
                sent += 100
            dots = said()
            took = time.monotonic() - start		# and what the machine did in between only makes it longer
            check(100 < rate < 200, f"unpaced, a second of firmware time is {rate} dots")
            check(dots <= rate * (took + CATCH_UP) + 2,
                  f"{sent} frames in {took:.2f} s, each waking rtlsim: {dots / rate:.2f} s of firmware time")
        finally:
            p.kill()
            p.wait()
    print("test_pace: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
