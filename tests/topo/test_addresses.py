#!/usr/bin/env python3
"""test_addresses.py - tools/rtlswitch.py --topo: the switches' own addresses, with nothing started.

    tests/topo/test_addresses.py

RTLPlayground makes a switch's MAC of its chip's UUID and lot number. Its BPDUs
leave from that address with the port's number for the last digit. So the MACs
in one topology have to differ before that digit. Else a BPDU can have another
switch's MAC, and the switches between the two look for that one on the wrong
side.

- 40 switches on one board file, more than one digit tells apart;
- a switch on each of the files in boards/.

Needs no root, no OVS and no rtlsim.
"""
import glob, os, shutil, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "../../tools"))
from rtlswitch import Net

failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def mac(board):
    """What the firmware's boot makes of the chip's identity ("Setting MAC to")"""
    uuid, lot = (int(board[k], 16).to_bytes(4, "big") for k in ("uuid", "lot"))
    return bytes([6, lot[0] ^ lot[2], lot[1] ^ lot[3], uuid[0] ^ uuid[3], uuid[1] ^ uuid[3], uuid[2] ^ uuid[3]]).hex()


def main():
    d = tempfile.tempdir = tempfile.mkdtemp(prefix="rtlsim-topo-")		# Net()'s folders go there, too
    files = sorted(glob.glob(os.path.join(HERE, "../../boards/*.json")))
    for what, boards in (("40 switches on one board file", [{}] * 40),
                         (f"one on each of the {len(files)} files in boards/", [{"board": f} for f in files])):
        net = Net("none.bin", {"switches": {f"s{i}": b for i, b in enumerate(boards)}})
        macs = [mac(lab.board) for lab in net.labs.values()]
        blocks = {}
        for m in macs:
            blocks.setdefault(m[:-1], []).append(m[-1])
        alike = [f"{k}{'/'.join(v)}" for k, v in blocks.items() if len(v) > 1]
        check(len(macs) == len(boards) > 1 and not alike,
              f"{what}: the MACs differ before the last digit, {macs[0]}, {macs[1]} ... {macs[-1]}{'; not: ' + ', '.join(alike[:3]) if alike else ''}")
    shutil.rmtree(d)
    print("test_addresses: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
