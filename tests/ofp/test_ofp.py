#!/usr/bin/env python3
"""test_ofp.py - rtlsim as an OpenFlow controller (src/net/openflow.h), without OVS.

    tests/ofp/test_ofp.py [--rtlsim build/rtlsim]

The test is the switch: it connects to rtlsim --ofp, keeps the flow table it
is given and passes frames up, and it sends OVS's messages when it wants to.
The image is an endless loop. A learned host is still known

- after a new connection: rtlsim deletes its flows and installs them again,
  and OVS's notice of the old learn flow's delete comes after that;
- after a move to another port and back, the notices again late;

and no longer once its learn flow really went: its idle timeout has run out,
or someone deleted it. Then its next frame has it learned again.

1,000 new hosts at once are learned together, not with a compile for each, and
none is lost when the switch is slow to read what rtlsim makes of them.

With 300 hosts, OVS has as many notices to send. While they wait for room it
reads nothing, so rtlsim has to read them while it waits to send its rules.

The switch goes from the old flows to the new ones in one step, a bundle, also
with a new connection, if it still has the flows from before. A switch that
doesn't know bundles, or refuses a flow, gets the flows one by one, and then has
all that it takes.
"""
import argparse, fcntl, os, select, socket, struct, subprocess, sys, tempfile, termios, threading, time
HERE = os.path.dirname(os.path.abspath(__file__))

HELLO, ERROR, ECHO_REQUEST, ECHO_REPLY, EXPERIMENTER, PACKET_IN, FLOW_REMOVED, PORT_STATUS, FLOW_MOD, BARRIER_REQUEST, METER_MOD = 0, 1, 2, 3, 4, 10, 11, 12, 14, 20, 29
ADD = 0						# a FLOW_MOD's command; the others here delete
METER_ADD, METER_MODIFY, METER_DELETE, ALL_METERS = 0, 1, 2, 0xffffffff
ONF, CONTROL, ADD_MESSAGE = 0x4f4e4600, 2300, 2301	# EXPERIMENTER messages about a bundle
OPEN, OPENED, COMMIT, COMMITTED = 0, 1, 4, 5	# what a CONTROL does
ATOMIC = 1					# a bundle's flag; 2 is that the order counts, as it does in OVS anyway
IDLE_TIMEOUT, DELETE = 0, 2			# a FLOW_REMOVED's reason
IN_PORT = 0x80000004				# its OXM header
PACKET_OUT = 13					# a frame that rtlsim sends
LEARN, L2 = 1, 2				# tables (src/fabric/compiler.h)
P, Q = 5, 6					# two front ports, as OpenFlow has them
IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Switch:
    """The switch's end of an OpenFlow 1.3 connection. flows: (table, priority, match) -> cookie; acts: a flow -> its
    instructions; meters: ID -> flags, band, its length, rate, burst; got: the messages about either, (kind, command);
    refused: what OVS doesn't take; out: the frames that rtlsim sends, (port, frame); compiles: how often it has compiled
    its flows and sent what is new, which it ends with a BARRIER_REQUEST; step: called after each change of the flows, and
    a bundle is one; bundles: whether it knows them; takes: whether it does a flow"""
    wrong = []		# messages about bundles that OVS refuses or that make no sense, to any switch

    def __init__(self, path, flows=(), meters=(), step=lambda: None, bundles=True, takes=lambda flow: True):
        self.flows, self.meters, self.buf = dict(flows), dict(meters), b""
        self.got, self.refused, self.names, self.acts, self.out, self.compiles = [], [], {}, {}, [], 0
        self.step, self.bundles, self.takes, self.bundle = step, bundles, takes, None
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(10)
        self.sock.connect(path)
        self.send(HELLO)
        for p in P, Q:		# they have a link: rtlsim learns nothing from a port without one
            self.send(PORT_STATUS, struct.pack("!B7xI60x", 2, p))

    @staticmethod
    def message(kind, body=b"", xid=1):
        return struct.pack("!BBHI", 4, kind, 8 + len(body), xid) + body

    def send(self, kind, body=b"", xid=1):
        self.sock.sendall(self.message(kind, body, xid))

    def sync(self):
        """Take what rtlsim sends for all that it was sent. It installs flows once it has read what is there, so
        they come before its answer to a second echo request, not to the first."""
        for _ in range(2):
            self.send(ECHO_REQUEST)
            self.take()

    def take(self):
        """Take what rtlsim sends, up to its answer to an echo request."""
        while True:
            while len(self.buf) < 8 or len(self.buf) < int.from_bytes(self.buf[2:4], "big"):
                got = self.sock.recv(65536)
                if not got:
                    raise RuntimeError("rtlsim closed the connection")
                self.buf += got
            n = int.from_bytes(self.buf[2:4], "big")
            kind, xid, body, self.buf = self.buf[1], int.from_bytes(self.buf[4:8], "big"), self.buf[8:n], self.buf[n:]
            if kind == ECHO_REPLY:
                return
            if kind == FLOW_MOD and self.does_take(body, xid):
                self.flow_mod(body)
                self.step()
            if kind == EXPERIMENTER:
                self.about_a_bundle(body, xid)
            if kind == METER_MOD:
                self.meter_mod(body)
            if kind == PACKET_OUT:		# with one action, the output
                self.out.append((int.from_bytes(body[20:24], "big"), body[32:]))
            self.compiles += kind == BARRIER_REQUEST

    def error(self, kind, code, xid):
        self.send(ERROR, struct.pack("!HH", kind, code), xid)

    def about_a_bundle(self, b, xid):
        """As ovs-ofctl 3.5.0 --bundle sends them to OVS, and as OVS answers: if it doesn't take one of the flows, the commit gets
        an error for that one, and another for itself, and no flow changes"""
        who, what, number, kind, flags = struct.unpack_from("!IIIHH", b)
        if not self.bundles:
            self.error(1, 3, xid)		# it doesn't know such a message
        elif (who, what, kind) == (ONF, CONTROL, OPEN) and self.bundle is None:
            self.bundle = [(number, flags)]
            self.send(EXPERIMENTER, struct.pack("!IIIHH", who, what, number, OPENED, 0), xid)
        elif not self.bundle or (who, number, flags) != (ONF, *self.bundle[0]):
            self.wrong.append(b.hex())
        elif what == ADD_MESSAGE and struct.unpack_from("!BBHI", b, 16) == (4, FLOW_MOD, len(b) - 16, xid):
            self.bundle.append((b[24:], xid))
        elif (what, kind) == (CONTROL, COMMIT) and len(self.bundle) > 1:
            (_, *flow_mods), self.bundle = self.bundle, None
            if not all(self.does_take(*m) for m in flow_mods):
                self.error(0xffff, 2313, xid)
                return
            for i, (m, _) in enumerate(flow_mods, 1):
                self.flow_mod(m)
                if not flags & ATOMIC or i == len(flow_mods):
                    self.step()
            self.send(EXPERIMENTER, struct.pack("!IIIHH", who, what, number, COMMITTED, 0), xid)
        else:
            self.wrong.append(b.hex())

    @staticmethod
    def flow(b):
        return b[16], int.from_bytes(b[22:24], "big"), b[40:40 + int.from_bytes(b[42:44], "big")]

    def does_take(self, b, xid):
        ok = b[17] != ADD or self.takes(self.flow(b))
        if not ok:
            self.error(12, 2, xid)
        return ok

    def flow_mod(self, b):
        table, command, f = b[16], b[17], self.flow(b)
        self.got.append((FLOW_MOD, command))
        if command == ADD:
            self.flows[f], self.names[f] = b[:8], None
            at = 40 + (len(f[2]) + 7) // 8 * 8
            self.acts[f] = b[at:]
            while at < len(b):		# the instructions
                kind, n = struct.unpack_from("!HH", b, at)
                if kind == 6:
                    self.names[f], = struct.unpack_from("!I", b, at + 4)
                    if self.names[f] not in self.meters:
                        self.refused.append(f"a flow that names meter {self.names[f]}, which isn't there")
                at += n
        elif table == 0xff:
            self.flows.clear()
        else:
            self.flows.pop(f, None)

    def meter_mod(self, b):
        command, flags, meter = struct.unpack_from("!HHI", b)
        self.got.append((METER_MOD, command))
        if command == METER_DELETE:		# and the flows that name it
            gone = list(self.meters) if meter == ALL_METERS else [meter]
            self.meters = {m: x for m, x in self.meters.items() if m not in gone}
            self.flows = {f: c for f, c in self.flows.items() if self.names.get(f) not in gone}
        elif (command == METER_ADD) == (meter in self.meters):
            self.refused.append(f"{'another' if command == METER_ADD else 'a change of'} meter {meter}")
        else:
            self.meters[meter] = flags, *struct.unpack_from("!HHII", b, 8)

    def packet_in(self, port, mac):
        """A frame from mac in on a port, as the learn table sends it up."""
        f = b"\xff" * 6 + mac + b"\x81\x00\x00\x01\x08\x06" + bytes(46)
        return self.message(PACKET_IN, struct.pack("!IHBBQHHII4x2x", 0xffffffff, len(f), 0, LEARN, 0, 1, 12, IN_PORT, port) + f)

    def frame(self, port, mac):
        """A host's frame. Returns its learn flow and that one's cookie."""
        self.sock.sendall(self.packet_in(port, mac))
        self.sync()
        return next((f, c) for f, c in self.flows.items() if f[0] == LEARN and mac in f[2])

    def burst(self, port, macs):
        """A frame from each, all in one go, and rtlsim's answers are only read once they fill the connection, as by a switch
        that is slow: it has to wait then, and to lose none. Returns how often it compiled its flows for them."""
        before = self.compiles
        data = b"".join(self.packet_in(port, m) for m in macs) + self.message(ECHO_REQUEST)
        t = threading.Thread(target=self.sock.sendall, args=(data,))	# rtlsim answers while it reads
        t.start()
        select.select([self.sock], [], [], 10)		# until the first of them, or the connection's end
        came = None
        while (waiting := struct.unpack("i", fcntl.ioctl(self.sock, termios.FIONREAD, bytes(4)))) != came:		# bytes to be read
            came = waiting
            time.sleep(0.05)
        self.take()
        t.join()
        self.sync()
        return self.compiles - before

    @staticmethod
    def removed(flow_cookie, reason):
        (table, priority, match), cookie = flow_cookie
        return (cookie + struct.pack("!HBBIIHHQQ", priority, reason, table, 0, 0, 300, 0, 0, 0)
                + match + bytes(-len(match) % 8))

    def notice(self, flow_cookie, reason):
        """OVS's notice that a flow went, whatever is in the table by now"""
        self.send(FLOW_REMOVED, self.removed(flow_cookie, reason))
        self.sync()

    def notices(self, flows, reason):
        """Its notices of many: the first half of all, up to the middle of a notice, at once, and the rest when rtlsim is sending its
        rules for those, with room for a few at a time. Until all are through, it reads nothing. False if rtlsim doesn't take them"""
        bodies = [self.removed(f, reason) for f in flows]
        b = b"".join(struct.pack("!BBHI", 4, FLOW_REMOVED, 8 + len(b), 1) + b for b in bodies)
        try:
            self.sock.sendall(b[:len(b) // 2 + 20])
            select.select([self.sock], [], [], 10)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1)
            self.sock.sendall(b[len(b) // 2 + 20:])
        except TimeoutError:
            return False
        return True

    def goes(self, flow_cookie, reason):
        """The flow goes, not by rtlsim's doing, and OVS tells"""
        del self.flows[flow_cookie[0]]
        self.notice(flow_cookie, reason)

    def known(self, mac, port):
        """mac has a learn flow for the port, and a flow to it"""
        return (any(f[0] == LEARN and mac in f[2] and struct.pack("!II", IN_PORT, port) in f[2] for f in self.flows)
                and any(f[0] == L2 and mac in f[2] for f in self.flows))

    def until(self, cond):
        end = time.monotonic() + 5
        while not cond() and time.monotonic() < end:
            self.sync()


def connect(path, *had, **does):
    """The switch connects, as soon as rtlsim listens. It may have flows and meters from before."""
    for _ in range(1000):
        try:
            return Switch(path, *had, **does)
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.01)
    raise RuntimeError("rtlsim doesn't listen")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    h1, h2, h3, h4, h5, h6, h7, h8, h9 = (bytes.fromhex(f"0200000000{i:02x}") for i in range(1, 10))
    with tempfile.TemporaryDirectory(prefix="rtlsim-ofp-") as d:
        image, path = os.path.join(d, "loop.bin"), os.path.join(d, "ofp.sock")
        with open(image, "wb") as f:
            f.write(IMAGE)
        p = subprocess.Popen([a.rtlsim, "--image", image, "--ofp", path, "--cycles", "0"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            sw = connect(path)
            old = sw.frame(P, h1)
            check(sw.known(h1, P), "a host's first frame: it is learned")

            sw.sock.close()
            sw = connect(path)
            sw.sync()
            check(sw.known(h1, P), "a new connection: its flows are installed again")
            sw.notice(old, DELETE)
            check(sw.known(h1, P), "the old learn flow's delete, told after that: the host is still known")

            steps = []
            sw.step = lambda: steps.append(sw.known(h2, P) or sw.known(h2, Q))
            there, back = sw.frame(P, h2), sw.frame(Q, h2)
            sw.frame(P, h2)
            sw.until(lambda: sw.known(h2, P))		# 5 ms later, as it had moved before
            check(steps == [True] * 3, f"a host that moves to another port and back: the switch knows it at each step, and there are three {steps}")
            sw.notice(there, DELETE)
            sw.notice(back, DELETE)
            check(sw.known(h2, P), "the deletes told late: it is still known")

            sw.goes(sw.frame(P, h3), IDLE_TIMEOUT)
            check(not any(h3 in f[2] for f in sw.flows), "a learn flow's idle timeout: its host is aged out")

            sw.goes(sw.frame(P, h4), DELETE)
            gone = not any(h4 in f[2] for f in sw.flows)
            sw.frame(P, h4)
            check(gone and sw.known(h4, P),
                  "a learn flow deleted by hand: its host is aged out, and learned again from its next frame")

            full, sizes = set(sw.flows), []

            def again(new, **does):
                """A new connection. The switch still has its flows from before, and one that nobody wants. Then there is a new host.
                Returns which flows it lacks, which it shouldn't have, how many it had after each step, and whether it knows the host"""
                nonlocal sw, full
                had = {**sw.flows, (L2, 9, b"old"): bytes(8)}
                sw.sock.close()
                sizes.clear()
                sw = connect(path, had, step=lambda: sizes.append(len(sw.flows)), **does)
                for _ in range(3):		# what it refuses has rtlsim send more
                    sw.sync()
                got = full - set(sw.flows), set(sw.flows) - full, list(sizes)
                sw.frame(P, new)
                full |= {f for f in sw.flows if new in f[2]}
                return *got, sw.known(new, P)

            n, got = len(full), again(h5)
            check(got == (set(), set(), [n], True), f"a new connection to a switch that still has flows: one step from those to the right ones {got}")
            lacks, more, steps, learned = again(h6, bundles=False)
            check((lacks, more, steps.count(0), learned) == (set(), set(), 1, True),
                  f"a switch that doesn't know bundles is emptied once and has all flows, too, and learns a new host {lacks, more, steps}")
            to_h1 = max((f for f in full if f[0] == L2 and h1 in f[2]), default=None)
            lacks, more, _, learned = again(h7, takes=lambda f: f != to_h1)
            check((lacks, more, learned) == ({to_h1}, set(), True), f"one that refuses the flow to one host has all the others, and learns a new host {lacks, more}")
            connect(path).sock.close()		# waits behind the one there is, and is gone when rtlsim comes to it
            n, got = len(full), again(h8)
            check(got == (set(), set(), [n], True), f"and the next connection gets its flows in one step again, though one broke off in between {got}")
            sizes.clear()
            sw.error(2, 9, 1)		# an echo request or its like
            sw.sync()
            check(not sizes, f"an error about something else than a bundle: the flows stay as they are {sizes}")

            sizes.clear()
            n = sw.compiles
            sw.send(PORT_STATUS, struct.pack("!B7xI60x", 2, 8))
            sw.sync()
            check(sw.compiles == n + 1 and not sizes, f"a link comes up on a port that no flow is for: the flows are compiled, and none changes {sw.compiles - n, sizes}")

            def reconnect():
                nonlocal sw
                sw.sock.close()
                sw = connect(path)

            def still_known(old, reason):
                """OVS tells of all these flows before it reads on. How many of the hosts are known then? -1: rtlsim doesn't take it"""
                if not sw.notices(old, reason):
                    return -1
                sw.sync()
                return sum(sw.known(m, P) for m in many)

            many = [bytes((2, 0, 0, 1, i >> 8, i & 0xff)) for i in range(300)]
            old = [sw.frame(P, m) for m in many]
            reconnect()
            n = still_known(old, DELETE)
            check(n == 300, f"300 hosts, and a new connection: OVS tells of all their old flows before it reads on, and they are still known {n}")
            reconnect()
            old = [sw.frame(P, m) for m in many]
            for f, _ in old:
                del sw.flows[f]
            n = still_known(old, IDLE_TIMEOUT)
            check(n == 0, f"their idle timeouts: OVS tells of all before it reads on, and they are aged out {n}")
            reconnect()
            sw.notices([sw.frame(P, m) for m in many], IDLE_TIMEOUT)
            reconnect()
            sw.frame(P, h9)
            check(sw.known(h9, P), "the same, and the connection breaks before OVS reads on: the next one works")

            many = [bytes((2, 0, 0, 1, i >> 8, i & 0xff)) for i in range(1000)]	# all fit the L2 table's buckets
            times = sw.burst(P, many)
            macs = b"".join(f[2] for f in sw.flows if f[0] == LEARN)
            check(all(m in macs for m in many) and 0 < times < 50, f"{len(many)} new hosts at once: all learned, with {times} compiles")
            check(not Switch.wrong, f"no message about a bundle that OVS would refuse {Switch.wrong}")
        finally:
            p.terminate()
            p.wait()
    print("test_ofp: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
