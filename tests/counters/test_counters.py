#!/usr/bin/env python3
"""test_counters.py - a port's counters count what passes it (src/sys/tables.h), without a firmware.

    tests/counters/test_counters.py [--rtlsim build/rtlsim]

The image reads a few of the counters again and again, as a firmware does
(STAT_GET, 0x0f60), and sends them out of its UART. Then:

- with --nic, the frames on the wire count, both ways, and their bytes with
  the FCS, for a short one as many as on a cable; the image sends two frames.
  One that the chip drops counts too, but none does while the port is off;
- with --ofp, what Open vSwitch says has passed its ports, less what it had
  before rtlsim came, with a port that is made anew starting over, and with
  what passed while the connection was gone. The test stands in for Open
  vSwitch;
- what comes to a port whose MAC the firmware forces down doesn't count, though
  Open vSwitch does count it; to the frame, both when that starts and ends;
- a chip reset clears them. The image does that, and the other, when it is sent
  a character;
- only a PHY in the chip counts: four on an RTL8372, eight on an RTL8373;
- a port has 52 counters, and the next port's follow;
- under --control nothing counts but what stat set says.
"""
import argparse, os, select, socket, struct, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), os.path.join(HERE, "../phy")]
from rtlsim_ctl import Sim, SimError
from test_port_off import OFF, code, power

BOARDS = os.path.join(HERE, "../../boards")
BOARD = os.path.join(BOARDS, "swgt024_v2_0_unmanaged.json")
P, CAGE = 4, 8				# physical: a copper port, an SFP cage's
# as RTLPlayground's web page has them: octets in and out, the flexible sets, queue 0, good out and in, errors, the PHY's
OCTETS_IN, OCTETS_OUT, QUEUE_0, GOOD_OUT, GOOD_IN, ERRORS, PHY_OUT, PHY_IN = 0, 1, 45, 46, 47, 48, 49, 50
FORCE = 0x6344 + 4 * P			# the port's MAC: 0x195 forces its link down, 0x194 doesn't
EACH = 52				# counters a port has: the next port's follow
READ = [(p, c) for p in (P, CAGE, 0, 3) for c in (OCTETS_IN, OCTETS_OUT, 29, 30, 31, 32, QUEUE_0, GOOD_OUT, GOOD_IN, ERRORS, PHY_OUT, PHY_IN)]
READ += [(P - 1, EACH + OCTETS_IN)]
SWITCH = {0x4e1c: 0x001001, 0x4e20: 0x001001, 0x4e24: 0x001001, 0x4e28: 0x001001, 0x4e2c: 0x001001,	# PVID 1
          0x5cb8: 1 << 25 | 0x1f8 << 10 | 0x3f8, 0x5cac: 1 << 16 | 3 << 8 | 3,			# VLAN 1 on every port
          0x7844: 0x7fd, 0x7860: 1}		# the CPU's port: room for sending, and sending on
SENT = 100, 42				# bytes in the frames that the image sends
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def mov(*writes):
    """mov SFR,#value for each"""
    return b"".join(bytes((0x75, s, v)) for s, v in writes)


def write(addr, val):
    """The SFRs a firmware writes for a switch register, in order (src/sys/switch_core.h)"""
    return mov(*zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))


def stat_get(port, counter):
    return write(0x0f60, counter >> 3 << 8 | (counter << 5 | port << 1 | 1) & 0xff)


def show(addr):
    """The register's four bytes, out of the UART: mov SBUF,SFR for each"""
    return mov(*zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1))) + b"".join(bytes((0x85, s, 0x99)) for s in range(0xa4, 0xa8))


def image(path, first=b""):
    send, at = first, 0x8000
    for n in SENT:
        send += b"\x90\x01\x04\x74" + bytes((n,)) + b"\xf0"		# at 0x0104 in its RAM, the descriptor's length
        send += mov((0xb3, 0x00), (0xb4, 0x01), (0xb5, at & 0xff), (0xb6, at >> 8), (0xb7, (n + 15) // 8)) + write(0x7850, 1)
        at += (n + 15) // 8 * 8
    told = {b"r": write(0x0024, 1) + b"\x80\xfe",		# a chip reset, and sjmp to itself, until it comes
            b"d": write(FORCE, 0x195), b"f": write(FORCE, 0x194)}
    does = b"\xe5\x99\xc2\x98" + b"".join(b"\xb4" + c + bytes((len(do),)) + do for c, do in told.items())	# mov A,SBUF; clr RI; cjne A,#c, over it
    loop = bytes((0x30, 0x98, len(does))) + does		# jnb RI, over all that
    loop += b"".join(stat_get(*r) + show(0x0f64) + show(0x0f68) for r in READ) + bytes.fromhex("7a03 7b00 7c00 dcfe dbfa daf6")	# and 20 ms
    main = mov((0x98, 0x50)) + b"".join(write(*r) for r in SWITCH.items()) + send	# SCON: the UART receives
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + main + loop + b"\x02" + len(main).to_bytes(2, "big"))	# ljmp to the loop


class Counters:
    """rtlsim with these arguments, and what its image says"""

    def __init__(self, rtlsim, path, *args, board=BOARD):
        self.p = subprocess.Popen([rtlsim, "--image", path, "--board", board, "--cycles", "0", "--quiet", *args],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.said = b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.p.kill()
        self.p.wait()

    def read(self, seen=lambda: True, idle=lambda: time.sleep(0.01)):
        """{(port, counter): value}, as the image reads them a few of its rounds after `seen`. A time to wait
        wouldn't do: on a busy machine the simulator can take longer than that for a single round"""
        n, goal, end = 8 * len(READ), None, time.monotonic() + 60
        while goal is None or len(self.said) < goal:
            if time.monotonic() > end:
                raise RuntimeError("what takes far less on any machine hasn't come within a minute")
            idle()
            while select.select([self.p.stdout], [], [], 0)[0]:
                got = os.read(self.p.stdout.fileno(), 1 << 20)
                if not got:
                    raise RuntimeError("rtlsim has ended")
                self.said += got
            if goal is None and seen():
                goal = (len(self.said) // n + 4) * n
        last = self.said[len(self.said) // n * n - n:][:n]
        return dict(zip(READ, struct.unpack(f">{len(READ)}Q", last)))


def expected(port, phy, frames_in, bytes_in, frames_out, bytes_out):
    """What the counters should say of these, their bytes with the FCS"""
    return {(port, OCTETS_IN): bytes_in, (port, OCTETS_OUT): bytes_out, (port, 29): frames_out, (port, 30): frames_in << 32,
            (port, 31): frames_out, (port, 32): frames_in << 32, (port, QUEUE_0): frames_out, (port, GOOD_OUT): frames_out,
            (port, GOOD_IN): frames_in, (port, ERRORS): 0, (port, PHY_OUT): frames_out * phy, (port, PHY_IN): frames_in * phy}


def differ(got, want):
    return {f"port {p}, {c}": (got.get((p, c)), v) for (p, c), v in want.items() if got.get((p, c)) != v}


def wire(rtlsim, path, sock, off):
    def passed(path, *frames):
        """What the counters say after these frames on the wire"""
        with Counters(rtlsim, path, "--nic", sock, "--nic-port", str(P)) as c:
            s = socket.socket(socket.AF_UNIX)
            while s.connect_ex(sock) and c.p.poll() is None:
                time.sleep(0.01)
            c.read()		# the image is past what it does at first, such as switching the port off
            for f in frames:
                s.sendall(len(f).to_bytes(4, "big") + f)
            return c.read()
    lacp = bytes.fromhex("0180c2000002") + bytes(110)		# the chip drops these until it is told otherwise (src/sys/rma.h)
    octets = 10 * 204 + 64 + 1518
    wrong = differ(passed(path, *[bytes(200)] * 10, bytes(42), bytes(1514)),
                   {**expected(P, True, 12, octets, 2, 104 + 64), **expected(CAGE, False, 0, 0, 0, 0), (P - 1, EACH + OCTETS_IN): octets})
    check(not wrong, f"--nic: 12 frames in, of 200, 42 and 1514 bytes, and two out, of 100 and 42 {wrong or ''}")
    wrong = differ(passed(path, lacp, lacp), expected(P, True, 2, 240, 2, 104 + 64))
    check(not wrong, f"two that the chip drops count, too {wrong or ''}")
    wrong = differ(passed(off, bytes(200), lacp), expected(P, True, 0, 0, 0, 0))
    check(not wrong, f"with the port switched off, nothing comes in or goes out {wrong or ''}")


class Ovs:
    """The switch's end of the OpenFlow connection, as far as its ports' counts go"""

    def __init__(self, path, p):
        self.sock = socket.socket(socket.AF_UNIX)
        while self.sock.connect_ex(path) and p.poll() is None:
            time.sleep(0.01)
        self.buf, self.ports, self.asked = b"", {}, []
        self.send(0)

    def send(self, kind, body=b"", xid=1):
        self.sock.sendall(struct.pack("!BBHI", 4, kind, 8 + len(body), xid) + body)

    def again(self, times=1):
        """Says when rtlsim has asked for the counts that often from here on"""
        n = len(self.asked) + times
        return lambda: len(self.asked) >= n

    def run(self):
        """Answer what rtlsim has asked: a part of the reply for each port"""
        if not select.select([self.sock], [], [], 0.01)[0]:
            return
        self.buf += self.sock.recv(1 << 16)
        while len(self.buf) >= 8 and len(self.buf) >= (n := int.from_bytes(self.buf[2:4], "big")):
            kind, xid, body, self.buf = self.buf[1], int.from_bytes(self.buf[4:8], "big"), self.buf[8:n], self.buf[n:]
            if kind == 18 and body[:2] == b"\0\4":		# MULTIPART_REQUEST, PORT_STATS
                self.asked.append(time.monotonic())
                for i, (p, (fi, bi, fo, bo)) in enumerate(self.ports.items(), 1):
                    self.send(19, struct.pack("!HH4x", 4, i < len(self.ports)) + struct.pack("!I4x12QII", p + 1, fi, fo, bi, bo, *[0] * 8, 1, 0), xid)


def switch(rtlsim, path, sock):
    with Counters(rtlsim, path, "--ofp", sock) as c:
        ovs = Ovs(sock, c.p)
        ovs.ports = {P: (1000, 100000, 2000, 300000), CAGE: (7, 700, 0, 0)}
        got = c.read(ovs.again(2), ovs.run)
        wrong = differ(got, {**expected(P, True, 0, 0, 0, 0), **expected(CAGE, False, 0, 0, 0, 0)})
        check(not wrong, f"--ofp: what the switch had before doesn't count {wrong or ''}")
        ovs.ports = {P: (1005, 100500, 2007, 300700), CAGE: (7, 700, 1 << 33, 1 << 40)}
        got = c.read(ovs.again(), ovs.run)
        many = 1 << 33
        wrong = differ(got, {**expected(P, True, 5, 520, 7, 728),
                             **expected(CAGE, False, 0, 0, many, (1 << 40) + 4 * many), **{(CAGE, k): 0 for k in (29, 31, QUEUE_0)}})
        check(not wrong, f"what passes from then on does, also more than 32 bits hold, and those of 32 go round {wrong or ''}")
        ovs.ports[P] = (2, 200, 1, 60)
        got = c.read(ovs.again(), ovs.run)
        wrong = differ(got, expected(P, True, 7, 520 + 208, 8, 728 + 64))
        check(not wrong, f"a port that is made anew counts from 0 there, and on here {wrong or ''}")
        gap = lambda: min(b - a for a, b in zip(ovs.asked, ovs.asked[1:]))
        while gap() >= 0.35 and len(ovs.asked) < 40:		# on a busy machine every one of a few can take longer
            c.read(ovs.again(), ovs.run)
        check(0.2 < gap() < 0.35, f"rtlsim asks about four times a second (the shortest wait of {len(ovs.asked) - 1}: {gap():.2f} s)")
        ports = ovs.ports
        ovs.sock.close()
        c.read()
        ovs = Ovs(sock, c.p)
        ovs.ports = {**ports, P: (12, 1200, 1, 60)}
        got = c.read(ovs.again(), ovs.run)
        wrong = differ(got, expected(P, True, 17, 728 + 1040, 8, 728 + 64))
        check(not wrong, f"the switch connects anew: what passed meanwhile counts, too {wrong or ''}")
        ovs.ports[P] = (18, 1800, 1, 60)
        c.p.stdin.write(b"d")
        got = [c.read(ovs.again(2), ovs.run)]
        ovs.ports[P] = (118, 11800, 1, 60)
        got.append(c.read(ovs.again(), ovs.run))
        ovs.ports[P] = (1018, 101800, 1, 60)
        c.p.stdin.write(b"f")
        got.append(c.read(ovs.again(2), ovs.run))
        ovs.ports[P] = (1019, 101900, 3, 260)
        got.append(c.read(ovs.again(), ovs.run))
        down, up = expected(P, True, 23, 728 + 1040 + 624, 8, 728 + 64), expected(P, True, 24, 728 + 1040 + 624 + 104, 10, 728 + 64 + 208)
        wrong = [differ(g, want) for g, want in zip(got, (down, down, down, up))]
        check(not any(wrong), f"the MAC's link forced down: what came before counts, what comes then doesn't, and with it free it counts on {wrong}")
        c.p.stdin.write(b"r")
        got = c.read(ovs.again(2), ovs.run)
        ovs.ports[P] = (1022, 102200, 7, 660)
        got = got, c.read(ovs.again(), ovs.run)
        wrong = differ(got[0], {**expected(P, True, 0, 0, 0, 0), **expected(CAGE, False, 0, 0, 0, 0)}) | differ(got[1], expected(P, True, 3, 312, 4, 416))
        check(not wrong, f"a chip reset clears them, and they count on from 0 {wrong or ''}")


def phys(rtlsim, path, sock):
    """The ports of the SerDes: a cage's on every board, or a PHY's that isn't in the chip"""
    for board, own, other, what in (("hasivo_s600w_4gt_2xgt_se", (4, 5), (3, 8), "an RTL8372 with two PHYs beside it"),
                                    ("keeplink_kp_9000_9xhpml_v1_2", (0, 3), (8,), "an RTL8373 with a cage")):
        with Counters(rtlsim, path, "--ofp", sock, board=os.path.join(BOARDS, board + ".json")) as c:
            ovs = Ovs(sock, c.p)
            ovs.ports = dict.fromkeys((*own, *other), (0, 0, 0, 0))
            c.read(ovs.again(), ovs.run)
            ovs.ports = dict.fromkeys((*own, *other), (3, 300, 2, 200))
            got = c.read(ovs.again(), ovs.run)
        wrong = {}
        for p in {*own, *other} & {p for p, _ in READ}:
            wrong |= differ(got, expected(p, p in own, 3, 312, 2, 208))
        check(not wrong, f"{what}: the PHYs of ports {own} count, not of {other} {wrong or ''}")


def control(rtlsim, path):
    with Sim(path, board=BOARD, rtlsim=rtlsim, args=["--quiet"]) as s:
        def counter(c):
            for sfr, v in zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (0x0f, 0x60, 0, 0, c >> 3, (c << 5 | P << 1 | 1) & 0xff, 3)):
                s.poke(f"s:{sfr:#x}", [v])
            for sfr, v in zip((0xa2, 0xa3, 0xa0), (0x0f, 0x68, 1)):
                s.poke(f"s:{sfr:#x}", [v])
            return int.from_bytes(b"".join(s.peek(f"s:{x:#x}", 1) for x in range(0xa4, 0xa8)), "big")
        s.link(P)
        s.nic_inject(P, bytes(100))
        got = counter(GOOD_IN)
        s.cmd(f"stat set {P} {GOOD_IN} 1234")
        check((got, counter(GOOD_IN)) == (0, 0x1234), f"--control: a frame in doesn't count, and stat set says what does ({got}, {counter(GOOD_IN):#x})")
        for p, c, v in (P, EACH - 1, 51), (P + 1, 0, 100), (P + 1, 11, 111):
            s.cmd(f"stat set {p} {c} {v:x}")
        got = [counter(c) for c in (EACH - 1, EACH, 63)]
        check(got == [51, 100, 111], f"a port's 52nd is its last: the next port's first 12 follow ({got})")
        try:
            said = s.cmd(f"stat set {P} {EACH} 1")
        except SimError as e:
            said = str(e)
        check("counter 0-51" in str(said), f"and stat set has no other ({said})")
        s.cmd("reset")
        check(counter(GOOD_IN) == 0, f"until a chip reset ({counter(GOOD_IN):#x})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-counters-") as d:
        path = os.path.join(d, "counters.bin")
        image(path)
        image(off := os.path.join(d, "off.bin"), code(power(OFF, P)))
        wire(a.rtlsim, path, os.path.join(d, "n"), off)
        switch(a.rtlsim, path, os.path.join(d, "s"))
        phys(a.rtlsim, path, os.path.join(d, "p"))
        control(a.rtlsim, path)
    print("test_counters: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
