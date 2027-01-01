#!/usr/bin/env python3
"""test_flows_follow.py - an address that the firmware takes out of the chip's table is gone from Open vSwitch, too.

    tests/chip/test_flows_follow.py [--rtlsim build/rtlsim]

rtlsim makes new flows once its tables have changed (switch_tables::version), so
each way to change them has to say so. The image writes static addresses, and
with each byte that it gets on its UART it does one thing more. The test stands
in for Open vSwitch, and sees which of the addresses have flows:

- one more is written;
- one is cleared by its MAC;
- one is written again with age 0, and as no static one;
- one is read while the clear bit is set, which takes it out, too;
- those of one port are flushed.
"""
import os, select, subprocess, sys, tempfile, time
from chip import BOARD, check, results
from test_link_down import Ovs, P, Q, reg
from test_tables import BY_MAC, CLEAR, CTRL, IN, L2, METHOD, NEXT_UNICAST, WRITE, Tables, entry

MACS = [f"02:00:00:00:0{x}:01" for x in "abcdef"]
SWITCH = [(0x5310, 0xfffff), *((r, 0x001001) for r in range(0x4e1c, 0x4e30, 4))]		# every port forwards, PVID 1


def table(words=(0, 0, 0), method=BY_MAC, cmd=WRITE, index=0):
    """The registers for one command to the table, in order"""
    return [(METHOD, method), *zip(IN, words), (CTRL, index << 16 | L2 | cmd | 1)]


def flows(rtlsim):
    first = [table(entry(m, 1, P if m < MACS[4] else Q, static=1)) for m in MACS[:5]]
    with Tables(rtlsim) as c:
        for r in sum(first, []):
            c.write(*r)
        place = c.lookup(entry(MACS[2], 1, 0))[0] & 0xfff
    steps = [("five static addresses", sum(first, SWITCH), [0, 1, 2, 3, 4]),
             ("one more is written", table(entry(MACS[5], 1, Q, static=1)), [0, 1, 2, 3, 4, 5]),
             ("one is cleared by its MAC", table(entry(MACS[0], 1, 0), CLEAR), [1, 2, 3, 4, 5]),
             ("one is written again with age 0", table(entry(MACS[1], 1, P, age=0)), [2, 3, 4, 5]),
             ("one is read while the clear bit is set", table(method=NEXT_UNICAST | CLEAR, cmd=0, index=place), [3, 4, 5]),
             ("a port's are flushed, with the static ones", [(0x53dc, 4), (0x53d4, 1 << 16 | 1 << Q)], [3])]
    with tempfile.TemporaryDirectory(prefix="rtlsim-flows-") as d:
        image, sock = os.path.join(d, "steps.bin"), os.path.join(d, "ofp.sock")
        with open(image, "wb") as f:		# the header; mov SCON,#0x50: the UART receives; each step: mov SFR,#v, a dot out, jnb RI,. and clr RI
            f.write(b"\x00\x40" + b"\x75\x98\x50" + b"".join(b"".join(bytes((0x75, s, v)) for r in regs for s, v in reg(*r))
                                                         + b"\x75\x99." + b"\x30\x98\xfd" + b"\xc2\x98" for _, regs, _ in steps) + b"\x00\x80\xfd")
        p = subprocess.Popen([rtlsim, "--image", image, "--board", BOARD, "--ofp", sock, "--cycles", "0", "--quiet"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        try:
            ovs = None
            for what, _, want in steps:
                if ovs:
                    p.stdin.write(b"x")
                if not select.select([p.stdout], [], [], 60)[0] or p.stdout.read(1) != b".":
                    raise RuntimeError("the image doesn't say that it has done it")
                ovs = ovs or Ovs(sock)
                end, known = time.monotonic() + 5, None
                while known != want and time.monotonic() < end:
                    ovs.sync()
                    known = [i for i, m in enumerate(MACS) if ovs.knows(m)]
                check(known == want, f"{what}: there are flows for {known}")
        finally:
            p.kill()
            p.wait()


if __name__ == "__main__":
    sys.exit(results("test_flows_follow", flows))
