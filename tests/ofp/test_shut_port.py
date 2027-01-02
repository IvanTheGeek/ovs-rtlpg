#!/usr/bin/env python3
"""test_shut_port.py - a port that the firmware shuts is shut before anybody hears of it, without OVS or a firmware.

    tests/ofp/test_shut_port.py [--rtlsim build/rtlsim]

On the chip it is shut at once. Open vSwitch has the new flows soon, but lets
frames pass by the old ones for some milliseconds more (src/fabric/fabric.h).
The test stands in for it (test_ofp.py), and the image does something for each
character that it is sent: it shuts ports, opens others and sends frames.

- After a port was shut, the firmware's frames wait, and so does a port that it
  opens, until Open vSwitch has said that it has the flows that shut the port,
  however late that is, and ten more answers, one each millisecond at most. So
  one that is slow to answer, on a busy machine, gets more time. The same if one
  write shuts a port and opens another.
- Then they leave in the order in which they were sent. One from before the port
  was shut doesn't wait.
- If one more port is shut meanwhile, all waits for that one, too.
- It is the same for each of the chip's nine ports.
- Nothing waits if no port was shut, or for an Open vSwitch that is gone.
- A frame that came in at the port in those milliseconds, and that Open vSwitch
  tells of, teaches the switch no address there.
"""
import argparse, os, select, struct, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from test_ofp import ECHO_REPLY, ECHO_REQUEST, EXPERIMENTER, FLOW_MOD, IN_PORT, LEARN, P, PACKET_IN, Q, Switch

R = 7					# one more front port, as OpenFlow has them: one more than the chip
PORT_STATUS, PACKET_OUT, BARRIER_REQUEST, BARRIER_REPLY = 12, 13, 20, 21
CLASSIFY, FLOOD = 0, 3			# tables (src/fabric/compiler.h)
ANSWERS, WAIT = 11, 0.010		# what rtlsim waits for: that it has the flows, and ten more; seconds
PATIENCE = 60				# for what takes far less on any machine
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def mov(sfrs):
    """mov SFR,#value for each"""
    return b"".join(bytes((0x75, s, v)) for s, v in sfrs)


def reg(addr, val):
    """What a firmware writes for a switch register, in order (src/sys/switch_core.h)"""
    return mov(zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))


def states(p, q, r):
    """MSTP_STATES, all in one write, each port's state: 3 forwarding, 2 learning, 1 blocking, 0 disabled. The chip's other ports are forwarding"""
    return reg(0x5310, 0xfffff & ~(0x3f << 2 * (P - 1)) | (p | q << 2 | r << 4) << 2 * (P - 1))


# the firmware's frame, for port R alone as its CPU tag says: in the CPU's memory from 0x100 on, behind a descriptor
FRAME = b"\xff" * 6 + b"\x02\0\0\0\0\x99" + b"\x88\x99\x04\0\0\0" + (1 << R - 1).to_bytes(2, "big") + b"\x88\xb6" + bytes(46)
LOAD = b"\x90\x01\x00" + b"".join(bytes((0x74, v, 0xf0, 0xa3)) for v in bytes((0, 0, 0, 0, len(FRAME), 0, 0, 0)) + FRAME)	# movx @dptr,a
SEND = (b"\x90\x01\x1e\xe0\x04\xf0"		# its number, the payload's first byte, is one more
        + mov(zip(range(0xb3, 0xb8), (0x00, 0x01, 0x00, 0x80, 10))) + reg(0x7850, 1))		# to the NIC, which has room for one, and out
SETUP = (mov([(0x98, 0x50)]) + LOAD		# SCON: the UART receives
         + b"".join(reg(0x50c0 + 4 * p, 0x3f8) for p in range(3, 9)) + b"".join(reg(0x4e1c + 4 * i, 0x001001) for i in range(5))	# isolation, PVID 1
         + reg(0x5cb8, 1 << 25 | 0x1f8 << 10 | 0x3f8) + reg(0x5cac, 1 << 16 | 3 << 8 | 3)		# VLAN 1 on every port
         + reg(0x7844, 9) + reg(0x7860, 1) + states(3, 1, 3))
DOES = {"p": states(3, 1, 3), "q": states(1, 3, 3), "n": states(1, 1, 3), "a": states(3, 3, 3), "f": SEND,
        "x": states(1, 1, 3) + states(1, 3, 3) + SEND + SEND,		# a port shut, another opened, two frames
        "y": states(3, 1, 3) + SEND,					# a port shut and another opened in one write, and a frame
        "z": SEND + states(1, 1, 3) + SEND,				# a frame, a port shut, a frame
        **{str(s): states(s, 3, 3) for s in range(4)},
        **{"ABCDEFGHI"[p]: reg(0x5310, 0xfffff & ~(3 << 2 * p)) + SEND for p in range(9)}}	# one of the chip's ports shut alone, and a frame


def write_image(path):
    """For each character that it is sent, the image does what there is for it, and says so: a dot out of its UART"""
    loop, blocks = len(SETUP), b""
    start = loop + 10 + 6 * len(DOES) + 3		# of what there is to do
    table = b""
    for c, does in DOES.items():
        table += b"\xb4" + c.encode() + b"\x03\x02" + (start + len(blocks)).to_bytes(2, "big")		# cjne a,#c, over the ljmp
        blocks += does + b"\x02" + loop.to_bytes(2, "big")
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + SETUP + mov([(0x99, ord("."))]) + bytes.fromhex("3098fd e599 c298")	# jnb RI,.; mov a,SBUF; clr RI
                + table + b"\x02" + loop.to_bytes(2, "big") + blocks)


class Ovs(Switch):
    """What came from rtlsim since the test last asked, with the time: the ports that forward by the flows, if these are others
    than before, as "PR", and the numbers of the firmware's frames. asked: the requests to say that it has all up to there.
    It says so, from goes_on() on: to how many, and after how long"""

    def __init__(self, path):
        self.bodies, self.came, self.asked, self.open, self.answers, self.said, self.slow = {}, [], [], None, True, 0, 0
        super().__init__(path, step=self.changed)
        for p in P, Q, R:
            self.send(PORT_STATUS, struct.pack("!B7xI60x", 2, p))		# it is there, with a link

    def flow_mod(self, b):
        super().flow_mod(b)
        self.bodies[self.flow(b)] = b

    def changed(self):
        def forwards(name, p):
            port = struct.pack("!II", IN_PORT, p)
            into = not any(f[:2] == (CLASSIFY, 250) and port in f[2] for f in self.flows)
            out = any(f[0] == FLOOD and struct.pack("!HHI", 0, 16, p) in self.bodies[f] for f in self.flows)
            return name if into and out else name + "?" if into or out else ""
        now = "".join(map(forwards, "PQR", (P, Q, R)))
        if now != self.open:
            self.open = now
            self.came.append((time.monotonic(), now))

    def sync(self):
        """Take what rtlsim sends for all that it was sent, its flows too, which come before its answer to a second echo request"""
        for _ in range(2):
            self.send(ECHO_REQUEST)
            while self.take_one() != ECHO_REPLY:
                pass

    def take_one(self):
        while len(self.buf) < 8 or len(self.buf) < int.from_bytes(self.buf[2:4], "big"):
            got = self.sock.recv(65536)
            if not got:
                raise RuntimeError("rtlsim closed the connection")
            self.buf += got
        n = int.from_bytes(self.buf[2:4], "big")
        kind, xid, body, self.buf = self.buf[1], int.from_bytes(self.buf[4:8], "big"), self.buf[8:n], self.buf[n:]
        if kind == FLOW_MOD:
            self.flow_mod(body)
            self.step()
        elif kind == EXPERIMENTER:
            self.about_a_bundle(body, xid)
        elif kind == PACKET_OUT:		# with one action, and the number is the first byte behind the header
            self.came.append((time.monotonic(), body[46]))
        elif kind == BARRIER_REQUEST:
            self.asked.append(xid)
            if self.answers:
                time.sleep(self.slow)
                self.says(xid)
        return kind

    def until(self, enough, least=0.0):
        """What came, [what], once that is enough, and no sooner than after so many seconds; and when the first of it did"""
        start = time.monotonic()
        while not enough(came := [what for _, what in self.came]) or time.monotonic() < start + least:
            if time.monotonic() > start + PATIENCE:
                raise TimeoutError(f"in {PATIENCE} s there came only {came}")
            self.sync()
        at = self.came[0][0] if came else None
        self.came = []
        return came, at

    def gets(self, n, least=0.0):
        """The same, and enough is that many"""
        return self.until(lambda came: len(came) >= n, least)

    def learns(self, port, mac):
        """It tells of a frame from there that came in at the port. Does rtlsim have the sender there now?"""
        f = b"\xff" * 6 + mac + b"\x81\x00\x00\x01\x08\x06" + bytes(46)
        self.send(PACKET_IN, struct.pack("!IHBBQHHII4x2x", 0xffffffff, len(f), 0, LEARN, 0, 1, 12, IN_PORT, port) + f)
        self.sync()
        return self.known(mac, port)

    def says(self, xid):
        """It has all up to that request"""
        self.send(BARRIER_REPLY, xid=xid)
        self.said += 1

    def goes_on(self, slow=0):
        """It says that it has the flows, and the same to all that it is asked from now on, each after so many seconds. Returns when"""
        self.answers, self.said, self.slow, now = True, 0, slow, time.monotonic()
        self.says(self.asked[-1])
        return now


def one_by_one(ovs, does):
    """Open vSwitch says that it has the flows when the test wants it to. Was it as it should be at first?"""
    def keeps_back(what, n, least=0.0):
        """What came after these characters, while it says nothing"""
        ovs.answers = False
        does(what)
        return ovs.gets(n, least)[0]

    firsts, after, right, n = [], [], [], 0
    while len(firsts) < 10 and all(right) and all(x == ["R"] for x in firsts):
        what, opens, frames = (("x", "QR", 2), ("y", "PR", 1))[len(firsts) % 2]
        firsts.append(keeps_back(what, 1, 0.03))
        if firsts[-1] == ["R"]:
            said = ovs.goes_on()
            then, at = ovs.gets(1 + frames)
            after.append(1000 * (at - said))
            right.append(then == [opens, *range(n + 1, n + 1 + frames)])
            n += frames
    ok = firsts == [["R"]] * 10
    check(ok, "a port shut, another one opened and a frame or two sent, in several writes or in one, ten times: "
          f"the port is shut, and for 30 ms that is all {firsts[-1]}")
    if not ok:
        return False
    check(all(right), "now Open vSwitch says that it has the flows: the other port opens, and behind that the frames leave, in their order")
    check(min(after) >= 1000 * WAIT, f"no sooner than 10 ms after it said so: {min(after):.1f} to {max(after):.1f} ms")

    first, said = keeps_back("z", 2, 0.03), ovs.goes_on(slow=0.005)
    then, at = ovs.gets(1)
    check((first, then) == ([n + 1, "R"], [n + 2]), f"a frame, a port shut, a frame: the first one leaves at once, the second waits {first, then}")
    check(ovs.said == ANSWERS and at - said >= (ANSWERS - 1) * 0.005, f"for {ovs.said} answers, each of which takes 5 ms this time: {1000 * (at - said):.1f} ms")

    opened, sent = keeps_back("a", 1), keeps_back("f", 1)
    check((opened, sent) == (["PQR"], [n + 3]), f"two ports opened and none shut, then a frame: nothing waits for Open vSwitch to say anything {opened, sent}")

    first, one = keeps_back("qf", 1), ovs.asked[-1]
    first += keeps_back("np", 1)
    ovs.says(one)
    early, said = ovs.gets(0, 0.03)[0], ovs.goes_on()
    then, at = ovs.gets(2)
    check((first, early, then) == (["QR", "R"], [], ["PR", n + 4]) and at - said >= WAIT,
          f"a port shut, a frame, another port shut, the first one opened: all waits for the flows that shut the second {first, early, then}")
    return True


def each(ovs, does):
    """Which of the chip's ports make a frame wait when they are shut, and whether the frame leaves then"""
    waited = []
    for p in range(9):
        does("a")
        ovs.sync()
        ovs.came, ovs.answers = [], False
        does("ABCDEFGHI"[p])
        early = ovs.gets(0, 0.02)[0]
        ovs.goes_on()
        ovs.until(lambda came: came and came[-1] not in ("PQ", "PR", "QR"))
        waited += [p] if set(early) <= {"PQ", "PR", "QR"} else []
    check(waited == list(range(9)), f"each of the chip's nine ports is shut alone, and a frame sent: it waits {waited}")


def without(ovs, does, path):
    """Open vSwitch goes, and comes back"""
    ovs.answers = False
    does("x")
    ovs.gets(1)
    ovs.sock.close()			# before it has said so
    ovs = Ovs(path)
    ovs.until(lambda came: ovs.open == "QR")
    does("f")
    last = ovs.until(lambda came: came and came[-1] not in ("R", "QR"))[0][-1]
    check(ovs.open == "QR", f"Open vSwitch goes before it says that it has the flows, and comes back: the other port opens, and a later frame leaves {ovs.open, last}")

    ovs.sock.close()
    does("y")
    frames = 2 * ANSWERS
    for _ in range(frames):		# rtlsim looks for an answer at least once meanwhile, and a millisecond later than the last time
        time.sleep(0.002)
        does("f")
    ovs = Ovs(path)
    opened = ovs.gets(1)[0]
    does("f")
    came = ovs.gets(1)[0]
    check((opened, came) == (["PR"], [last + 1 + frames + 1]),
          f"a port shut and {1 + frames} frames sent while it isn't there: nothing of that waits for the next one {opened, came}")
    return ovs


def late(ovs, does):
    """A frame comes in at a port that the firmware has given another state by the time that Open vSwitch tells of it"""
    learned = {}
    for n, s in enumerate("3210"):
        does(s)
        learned[s] = ovs.learns(P, bytes((2, 0, 0, 0, 1, n)))
    check(learned == {"3": True, "2": True, "1": False, "0": False},
          f"a frame from a port that is forwarding by now, or learning, teaches an address; one from a port that is blocking or disabled doesn't {learned}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-shut-") as d:
        image, path = os.path.join(d, "does.bin"), os.path.join(d, "ofp.sock")
        write_image(image)
        p = subprocess.Popen([a.rtlsim, "--image", image, "--ofp", path, "--cycles", "0", "--quiet"], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)

        def done():
            if not select.select([p.stdout], [], [], PATIENCE)[0] or p.stdout.read(1) != b".":
                raise RuntimeError("the image doesn't say that it is done")

        def does(what):
            for c in what:
                p.stdin.write(c.encode())
                done()
        try:
            done()
            ovs = Ovs(path)
            ovs.until(lambda came: ovs.open == "PR")		# as the image begins. Before that it may get older flows
            if one_by_one(ovs, does):
                each(ovs, does)
                late(without(ovs, does, path), does)
            check(not Switch.wrong, f"and Open vSwitch would take every bundle {Switch.wrong[:1]}")
        except TimeoutError as e:
            check(False, f"waited for more: {e}")
        finally:
            p.kill()
            p.wait()
    print(f"test_shut_port: {'ALL PASS' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
