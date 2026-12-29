#!/usr/bin/env python3
"""test_link_down.py - the addresses learned on a port go with its link (src/sys/tables.h), without a firmware.

    tests/chip/test_link_down.py [--rtlsim build/rtlsim]

The image sets the switch up, with a static address on a port, and idles.
Under --control, frames teach the L2 table more of them there and on another
port. Then the first port loses its link, or gets another speed, for which a
real link goes and comes back: what was learned there is gone, and nothing
else is. The same when the firmware switches the port off, but nothing goes while
it has the chip keep them. It can have the chip forget a port's addresses, too,
which is the same code here.
The ports of a trunk group (src/sys/trunk.h) keep theirs until its last link goes.

With --ofp, the test stands in for Open vSwitch, which has flows for each
address in the table. They go with the link, too, and a frame that was on its
way to rtlsim when the link went brings none back. OVS also tells of a link
after the first frame that it brings: that one is learned with the link.
With the two ports as a trunk group, one link less costs no flow, and that
frame is learned. The host behind it is then known on both ports again as soon
as it sends something through the other.
"""
import argparse, os, socket, struct, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

P, Q = 4, 5			# physical ports
A, B, C, S = "02:00:00:00:0a:01", "02:00:00:00:0b:02", "02:00:00:00:0c:03", "02:00:00:00:0d:04"
D = "02:00:00:00:0e:05"
failures = 0


def check(got, want, msg):
    global failures
    print(("PASS  " if got == want else "FAIL  ") + msg + ("" if got == want else f": {got}, not {want}"))
    failures += got != want


def reg(addr, val):
    """The SFRs a firmware writes for a switch register, in order (src/sys/switch_core.h)"""
    return list(zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))


def power(port, on):
    """... and for a port's PHY: its power, register 0xa610 in MMD 31, as RTLPlayground writes it"""
    return list(zip((0xc2, 0xc3, 0xc4, 0xc5, 0xa6, 0xa7, 0xa0), (0xa6, 0x10, 31 << 3 | 1 << port >> 8, 1 << port & 0xff, 0x20 if on else 0x28, 0x58, 11)))


def image(path, group=0):
    m = bytes.fromhex(S.replace(":", ""))
    entry = (int.from_bytes(m[2:], "big"), (P & 3) << 30 | 1 << 29 | 1 << 16 | m[0] << 8 | m[1], 1 << 16 | 7 << 2 | P >> 2)
    regs = [(0x5310, 0xfffff), *((r, 0x001001) for r in range(0x4e1c, 0x4e30, 4)),		# every port forwards, PVID 1
            (0x4f38, group),		# TRK_MBR_CTRL
            (0x5cb0, 0), *zip((0x5cb8, 0x5cbc, 0x5cc0), entry), (0x5cac, 4 << 8 | 3)]		# S, static, on P
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + b"".join(bytes((0x75, s, v)) for r in regs for s, v in reg(*r))		# mov s,#v
                + b"\x00\x80\xfd")		# and round a nop: to itself would halt


def frame(mac, tag=b""):
    return b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) + tag + b"\x08\x00" + bytes(46)


class Ovs:
    """The switch's end of an OpenFlow 1.3 connection: its ports P and Q, the frames it hands up, and rtlsim's flows"""

    def __init__(self, path, p):
        self.sock = socket.socket(socket.AF_UNIX)
        while self.sock.connect_ex(path) and p.poll() is None:
            time.sleep(0.01)
        self.buf, self.flows = b"", {}
        self.sock.sendall(self.message(0))

    @staticmethod
    def message(kind, body=b"", xid=1):
        return struct.pack("!BBHI", 4, kind, 8 + len(body), xid) + body

    @staticmethod
    def port(p, down):
        """struct ofp_port: down is OFPPC_PORT_DOWN, and OFPPS_LINK_DOWN with it"""
        return struct.pack("!I4x6s2x16sII24x", p + 1, bytes((2, 0, 0, 0, 0, p)), b"port", down, down)

    def packet_in(self, p, mac):
        """What table 1, for learning, hands up: tagged for VLAN 1"""
        f = frame(mac, b"\x81\x00\x00\x01")
        return self.message(10, struct.pack("!IHBBQ", 0xffffffff, len(f), 1, 1, 0) + struct.pack("!HHII4x2x", 1, 12, 0x80000004, p + 1) + f)

    def run(self, seconds):
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self.sock.settimeout(left)
            try:
                self.buf += self.sock.recv(65536)
            except TimeoutError:
                break
            while len(self.buf) >= 8 and len(self.buf) >= (n := int.from_bytes(self.buf[2:4], "big")):
                kind, xid, body, self.buf = self.buf[1], int.from_bytes(self.buf[4:8], "big"), self.buf[8:n], self.buf[n:]
                if kind == 18 and body[:2] == b"\0\x0d":		# MULTIPART_REQUEST, PORT_DESC
                    self.sock.sendall(self.message(19, struct.pack("!HH4x", 13, 0) + self.port(P, 0) + self.port(Q, 0), xid))
                elif kind == 14 and body[17] != 3:		# FLOW_MOD: table, priority and match name a flow
                    flow = body[16:17] + body[22:24] + body[40:40 + int.from_bytes(body[42:44], "big")]
                    if body[17] == 0:		# an add: its cookie, and OFPFF_SEND_FLOW_REM
                        self.flows[flow] = body[:8], body[37] & 1
                    elif flow in self.flows:		# a strict delete, which OVS reports as it does ageing: FLOW_REMOVED, OFPRR_DELETE
                        cookie, tell = self.flows.pop(flow)
                        if tell:
                            match = flow[3:] + bytes(-(len(flow) - 3) % 8)
                            self.sock.sendall(self.message(11, cookie + flow[1:3] + b"\2" + flow[:1] + bytes(28) + match))

    def knows(self, mac):
        return any(bytes.fromhex(mac.replace(":", "")) in f for f in self.flows)

    def only_on(self, mac):
        """The port that the flow for a known sender names; None: known on each of a trunk group's; False: not known"""
        f = next((f for f in self.flows if f[0] == 1 and bytes.fromhex(mac.replace(":", "")) in f), b"")
        at = f.find(b"\x80\0\0\x04")		# OXM_OF_IN_PORT
        return int.from_bytes(f[at + 4:at + 8], "big") - 1 if at > 0 else None if f else False


def switch(rtlsim, path, sock, group=False):
    p = subprocess.Popen([rtlsim, "--image", path, "--ofp", sock, "--cycles", "0", "--quiet"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ovs = Ovs(sock, p)
        ovs.run(0.4)
        ovs.sock.sendall(ovs.packet_in(P, A) + ovs.packet_in(Q, B))
        ovs.run(0.4)
        check((ovs.knows(A), ovs.knows(B)), (True, True), "--ofp: a frame in on each of the ports, and there are flows for both")
        down, up = (ovs.message(12, struct.pack("!B7x", 2) + ovs.port(P, d)) for d in (1, 0))		# PORT_STATUS
        if group:
            was = ovs.only_on(A)
            ovs.sock.sendall(down + ovs.packet_in(P, C))
            ovs.run(0.4)
            check([ovs.knows(m) for m in (A, B, C)], [True, True, True],
                  "the two as a trunk group, the first loses its link: no flow goes, and the frame that was on its way brings one")
            check((was, ovs.only_on(A), ovs.only_on(B)), (None, P, None),
                  "the first port's address was known on both ports, and is now on that one alone, the other's still on both")
            ovs.sock.sendall(up)
            ovs.run(0.4)
            back = ovs.only_on(A)
            ovs.sock.sendall(down)
            ovs.run(0.4)
            check((back, ovs.only_on(A)), (None, P), "the first port's link comes back: known on both again, and once more not")
            ovs.sock.sendall(ovs.packet_in(Q, A))
            ovs.run(0.4)
            check((ovs.only_on(A), ovs.only_on(C)), (None, P), "a frame from it, in on the other port: known on both again")
            ovs.sock.sendall(ovs.message(12, struct.pack("!B7x", 2) + ovs.port(Q, 1)) + ovs.packet_in(Q, D))
            ovs.run(0.05)
            ovs.sock.sendall(up)
            ovs.run(0.4)
            check([ovs.knows(m) for m in (A, B, C, D)], [False] * 4,
                  "the other port loses its link, too: every flow goes, and a frame that was on its way brings none, "
                  "though the first port's link is back at once")
            return
        ovs.sock.sendall(down + ovs.packet_in(P, C))
        ovs.run(0.4)
        check((ovs.knows(A), ovs.knows(B), ovs.knows(C)), (False, True, False),
              "the first port loses its link: its flows go, and a frame that was on its way brings none")
        ovs.sock.sendall(ovs.packet_in(P, A))
        ovs.run(0.05)
        early = ovs.knows(A)
        ovs.sock.sendall(up)
        ovs.run(0.3)
        check((early, ovs.knows(A), ovs.knows(C)), (False, True, False),
              "a frame comes, and then the news of its link: learned with that, and the frame from before still isn't")
    finally:
        p.kill()
        p.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-link-") as d:
        path = os.path.join(d, "l2.bin")
        image(path)
        with Sim(path, rtlsim=a.rtlsim, stderr=subprocess.DEVNULL) as sim:
            def teach(port, mac):
                sim.nic_inject(port, frame(mac))

            def table():
                """{address: its port}"""
                rows = [[int(w, 16) for w in l.split()] for l in sim.block("table dump l2")]
                return {(b & 0xffff).to_bytes(2, "big").hex(":") + ":" + a.to_bytes(4, "big").hex(":"): b >> 30 | (c & 3) << 2
                        for _, a, b, c in rows}
            sim.link(P, True)
            sim.link(Q, True)
            sim.run(1)
            teach(P, A)
            teach(Q, B)
            check(table(), {S: P, A: P, B: Q}, "one address learned on each of two ports, and a static one")
            sim.link(P, False)
            check(table(), {S: P, B: Q}, "the first port loses its link: what it learned is gone, and only that")
            sim.link(P, True)
            teach(P, A)
            check(table(), {S: P, A: P, B: Q}, "the link is back: the port learns again")
            sim.link(P, True)
            check(table(), {S: P, A: P, B: Q}, "the same link once more: nothing goes")
            sim.link(P, True, "100m")
            check(table(), {S: P, B: Q}, "another speed: gone again")
            teach(P, B)
            sim.link(Q, False)
            check(table(), {S: P, B: P}, "an address that moved over to the first port stays when the other goes")

            def poke(sfrs):
                for s, v in sfrs:
                    sim.poke(f"s:{s:#x}", [v])

            def forget(ports, what=0):
                """As a firmware does: L2_FLUSH_CNF, which entries, and L2_FLUSH_CTRL"""
                poke(reg(0x53dc, what) + reg(0x53d4, 1 << 16 | ports))
            sim.link(Q, True)
            teach(Q, A)
            poke(power(P, False))
            check(table(), {S: P, A: Q}, "the firmware switches the first port off: gone, though its cable is in")
            poke(power(P, True))
            teach(P, B)
            check(table(), {S: P, A: Q, B: P}, "on again: the port learns")
            forget(1 << P)
            check(table(), {S: P, A: Q}, "the firmware has the first port's forgotten: the learned ones")
            teach(P, B)
            forget(1 << P | 1 << Q)
            check(table(), {S: P}, "both ports'")

            def group(ports):
                poke(reg(0x4f38, ports))		# TRK_MBR_CTRL
            group(1 << P | 1 << Q)
            teach(P, B)
            teach(Q, A)
            sim.link(P, False)
            check(table(), {S: P, A: Q, B: P}, "the two as a trunk group: the first port loses its link, and what it learned stays there")
            teach(Q, B)
            check(table(), {S: P, A: Q, B: Q}, "a frame from there through the other port: that one has the address")
            sim.link(P, True)
            teach(P, B)
            poke(power(P, False))
            check(table(), {S: P, A: Q, B: P}, "the firmware switches the first port off: what it learned stays there, too")
            poke(power(P, True))
            sim.link(P, True, "100m")
            teach(P, B)
            sim.link(Q, False)
            check(table(), {S: P, A: Q, B: P}, "the first port's link comes back and gets another speed, then the other's goes: they stay")
            sim.link(P, False)
            check(table(), {S: P}, "the last link goes: the group's are gone, on both ports")
            sim.link(P, True)
            teach(P, B)
            sim.link(P, True, "100m")
            check(table(), {S: P}, "one link back, and another speed for it: gone, too")
            sim.link(Q, True)
            teach(P, B)
            teach(Q, A)
            sim.link(P, False)
            group(1 << Q)
            check(table(), {S: P, A: Q, B: P}, "a port without a link is taken out of the group: it keeps its addresses (assumed)")
            sim.link(Q, False)
            check(table(), {S: P, B: P}, "then the other's link goes: only its own are gone")
            sim.link(P, True)
            sim.link(P, False)
            check(table(), {S: P}, "a link for the first port, and gone again: its own are, too")
            group(0)
            sim.link(P, True)
            sim.link(Q, True)
            teach(Q, A)
            forget(1 << P, 4)
            check(table(), {A: Q}, "the first port's, and the static ones with them")
            teach(P, B)
            poke(reg(0x5350, 1 << 4))		# L2_CTRL
            sim.link(P, False)
            sim.link(Q, True, "100m")
            check(table(), {A: Q, B: P}, "the firmware has the chip keep them: neither a lost link nor another speed takes any")
            poke(reg(0x5350, 0))
            sim.link(P, True)
            check(table(), {A: Q, B: P}, "it no longer does, and the first port's link comes back: that takes none")
            poke(reg(0x5350, 1 << 4) + power(P, False) + reg(0x5350, 0) + power(P, True))
            check(table(), {A: Q, B: P}, "nor does it when the firmware switched the port off, with that on, and switches it on")
            sim.link(P, False)
            check(table(), {A: Q}, "the link goes again: gone")
        switch(a.rtlsim, path, os.path.join(d, "s"))
        image(path, 1 << P | 1 << Q)
        switch(a.rtlsim, path, os.path.join(d, "t"), group=True)

    print(f"test_link_down: {'ALL PASS' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
