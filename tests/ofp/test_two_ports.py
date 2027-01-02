#!/usr/bin/env python3
"""test_two_ports.py - an address whose frames come in at two ports at once, as a loop has it: it belongs to the last one's.

    tests/ofp/test_two_ports.py [--rtlsim build/rtlsim]

A loop brings a frame in at a second port within microseconds. Open vSwitch has
no new flows by then, so the second frame passes by the same ones as the first.
They tell rtlsim of a frame whose sender isn't known on its port, and, once an
address has moved, of each frame from it (switch_tables::learn()).

The test stands in for Open vSwitch, and tells of a frame if the flows ask for it:

- one in at each of two ports, again and again: the address is at the second
  each time, and as a rule no flow changes meanwhile;
- a new address isn't asked about, and one that moved is, until many frames in a
  row came in at one port, or at those of one trunk group;
- a new address that takes the place of one that moved isn't asked about, either;
- a static address stays, and nobody asks about it;
- for one that moves again and again, new flows are compiled every 5 ms at most.
  They do follow in the end, and then none are compiled any more;
- of an address that came in at a port before its link was told of, and then at
  another, the later one counts, whichever link is told of first.
"""
import argparse, os, select, struct, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "../chip"))
import test_link_down
from test_link_down import P, Q, S

R, T = 6, 7				# two more physical ports
TELL = struct.pack("!HHI", 0, 16, 0xfffffffd)		# an action: output to the controller
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Ovs(test_link_down.Ovs):
    def asked(self, p, mac):
        """Do the flows have rtlsim told of a frame from this address that comes in there?"""
        flow = next((f for f in self.flows if f[0] == 1 and bytes.fromhex(mac.replace(":", "")) in f), None)
        return flow is None or self.only_on(mac) not in (None, p) or TELL in self.flows[flow][2]

    def frame(self, mac, *ports):
        """A frame from there, in at each of these ports, before there is any new flow"""
        self.sync(*[self.packet_in(p, mac) for p in ports if self.asked(p, mac)])

    def until(self, cond):
        """Does this hold, now or soon? What moves again has its flows follow 5 ms later"""
        end = time.monotonic() + 5
        while not cond() and time.monotonic() < end:
            self.sync()
        return cond()

    def link(self, p, down=0):
        self.sync(self.message(12, struct.pack("!B7x", 2) + self.port(p, down)))		# PORT_STATUS

    def asked_for(self, mac, *ports):
        """Frames from there, in at these ports by turns: how many until nobody asks any more"""
        for n in range(1000):
            if not self.asked(ports[n % len(ports)], mac):
                return n
            self.frame(mac, ports[n % len(ports)])
        return None


def macs():
    n = 0
    while True:
        n += 1
        yield f"02:00:00:00:{n >> 8:02x}:{n & 255:02x}"


def two_ports(ovs):
    new = macs()
    a, at, still = next(new), [], 0
    for _ in range(10):
        before = {f: v for f, v in ovs.flows.items() if f[0] == 1}
        ovs.frame(a, P, Q)
        still += before == {f: v for f, v in ovs.flows.items() if f[0] == 1}
        mark = next(new)		# a new address has its flows at once, and all that changed before has, with them
        ovs.frame(mark, P)
        ovs.until(lambda: ovs.knows(mark))
        at.append(ovs.only_on(a))
    check(at == [Q] * 10, f"ten frames, each in at port {P} and then at port {Q}: the address is at {at}")
    check(still >= 5, f"and in {still} of the ten rounds no flow changed")

    b = next(new)
    ovs.frame(b, P)
    first = ovs.asked(P, b)
    ovs.frame(b, Q)
    moved = ovs.until(lambda: ovs.only_on(b) == Q) and ovs.asked(Q, b)
    check((first, moved) == (False, True), "a new address isn't asked about, one that moved is")
    compiles = ovs.compiles
    n = ovs.asked_for(b, Q)
    compiles = ovs.compiles - compiles
    check(n is not None and n > 10 and compiles == 1, f"no longer after {n} more frames in a row from there, for which the flows are compiled {compiles} time")
    ovs.frame(b, P)
    check(ovs.until(lambda: ovs.only_on(b) == P) and ovs.asked(P, b), "one at the other port again: asked about again")

    ovs.frame(S, P, Q, P, Q)
    check(ovs.only_on(S) == P and not ovs.asked(P, S), "a static address stays at its port, and isn't asked about there")

    start, compiles = time.monotonic(), ovs.compiles
    for i in range(200):
        ovs.frame(a, (P, Q)[i % 2])
    took, compiles = time.monotonic() - start, ovs.compiles - compiles
    check(compiles <= took / 0.005 + 1, f"an address that moves 200 times in {1000 * took:.0f} ms: the flows are compiled {compiles} times, every 5 ms at most")
    follow = []
    for p in P, Q:
        ovs.frame(a, p)
        follow.append(ovs.until(lambda: ovs.only_on(a) == p))
    compiles = ovs.compiles
    time.sleep(0.05)		# at least
    ovs.sync()
    check(follow == [True, True] and ovs.compiles == compiles, f"they follow it to where it stays, and aren't compiled any more then ({ovs.compiles - compiles} times)")

    ovs.link(Q, 1)
    fresh = [next(new) for _ in range(5)]
    for m in fresh:
        ovs.frame(m, P)
    check(ovs.until(lambda: all(map(ovs.knows, fresh))) and not ovs.knows(a) and not any(ovs.asked(P, m) for m in fresh),
          "its port loses the link, and new addresses take the places there: they aren't asked about")

    c, d = next(new), next(new)
    ovs.sync(ovs.packet_in(R, c))		# no link yet
    ovs.sync(ovs.packet_in(P, c))
    ovs.sync(ovs.packet_in(T, d))
    ovs.sync(ovs.packet_in(R, d))
    ovs.link(R)
    ovs.link(T)
    check((ovs.only_on(c), ovs.only_on(d)) == (P, R), "a frame in at a port whose link isn't told of, then one at another: the later one counts, "
          f"not what the link brings: ports {ovs.only_on(c)} and {ovs.only_on(d)}")


def trunk(ovs):
    """P and Q are a group"""
    new = macs()
    a, b = next(new), next(new)
    ovs.frame(a, P)
    check(ovs.only_on(a) is None and not ovs.asked(P, a) and not ovs.asked(Q, a), "two ports of a trunk group: an address of one of them isn't asked about on either")
    ovs.link(R)
    ovs.frame(b, R)
    ovs.frame(b, P)
    moved = ovs.until(lambda: ovs.only_on(b) is None) and ovs.asked(P, b) and ovs.asked(Q, b)
    n = ovs.asked_for(b, Q, P)
    check(moved and n is not None and n > 10, f"one that moves there from a third port is, on both, and no longer after {n} more, by turns in at both")


def switch(rtlsim, path, sock, test):
    p = subprocess.Popen([rtlsim, "--image", path, "--ofp", sock, "--cycles", "0", "--quiet"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        if not select.select([p.stdout], [], [], 60)[0] or p.stdout.read(1) != b".":
            raise RuntimeError("the image doesn't say that the switch is set up")
        test(Ovs(sock))
    finally:
        p.kill()
        p.wait()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-two-") as d:
        for name, group, test in ("plain", 0, two_ports), ("trunk", 1 << P | 1 << Q, trunk):
            path = os.path.join(d, name + ".bin")
            test_link_down.image(path, group)
            switch(a.rtlsim, path, os.path.join(d, name), test)
    print("test_two_ports: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
