"""program.py - small 8051 programs, put together by hand, for tests of the processor (src/cpu).

write() makes an image of a main program and interrupt handlers. main() ends in
a loop that sleeps (PCON.0) or stays busy.
"""
import argparse, os, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

PCON, TCON, TMOD, TL0, TL1, TH0, TH1, CKCON, EXIF, PSBANK = 0x87, 0x88, 0x89, 0x8a, 0x8b, 0x8c, 0x8d, 0x8e, 0x91, 0x96
SCON, SBUF, IE, IP, T2CON, RCAP2L, RCAP2H, TL2, TH2, EIE, EIP = 0x98, 0x99, 0xa8, 0xb8, 0xc8, 0xca, 0xcb, 0xcc, 0xcd, 0xe8, 0xf8
RETI, NOP = b"\x32", b"\x00"
MAIN = 0x100			# where the main program is
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def mov(sfr, v):
    return bytes((0x75, sfr, v & 0xff))


def movs(**sfrs):
    """mov for each, by name"""
    return b"".join(mov(globals()[s], v) for s, v in sfrs.items())


def main(setup, sleep=True):
    return setup + (b"\x43\x87\x01\x80\xfb" if sleep else NOP + b"\x80\xfd")	# orl PCON,#1; sjmp to it / nop; sjmp to it


def write(path, main, handlers):
    """The image: main, and the handlers' code by vector, each its own RETI"""
    code = bytearray(MAIN) + main
    code[0:3] = b"\x02" + MAIN.to_bytes(2, "big")		# ljmp
    for vector, handler in handlers.items():
        code[vector:vector + len(handler)] = handler
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + bytes(code))


def results(name, *tests):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-cpu-") as d:
        for t in tests:
            t(a.rtlsim, os.path.join(d, "program.bin"))
    print(f"{name}: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0
