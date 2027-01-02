#!/usr/bin/env python3
"""test_cable.py - the computer at the other end of --nic's cable: does the switch learn it, and may it come in?

    tests/nic/test_cable.py [--rtlsim build/rtlsim]

No firmware and no Open vSwitch: the image sets a switch up, prints a dot every 6.4 ms of
firmware time, and ends when it gets a character. Then --print-flows has the address table.

- The switch learns who talks on the cable, and forgets who has been silent for --ageing S
  seconds. That is the table's own doing, also with --ofp, for the ports that Open vSwitch
  has: there its flows' idle timeout does it, and the flows for the cable's port have none.
- A port that spanning tree has closed takes nothing in but BPDUs, and one that is learning
  learns. tests/chip/test_intake.py has all the rules (src/sys/intake.h).

On a busy machine the firmware may lag, but never lead (test_pace.py). So what has to be
gone waits for the firmware's time, and what has to be there is tried again if the last
frame was too long ago.
"""
import argparse, os, re, select, socket, struct, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from flows import BOARD, SWITCH, write_image

P, Q = 4, 5			# physical: the cable's port, and another
STATES, TRAP_BPDU = 0x5310, {0x4ecc: 0x10, 0x6724: 9}
OTHER = ((0x5cb8, 0x11), (0x5cbc, (Q & 3) << 30 | 1 << 29 | 1 << 16 | 0x0200), (0x5cc0, 7 << 2 | Q >> 2), (0x5cac, 4 << 8 | 3))		# an address at that one, as if learned
# mov SCON,#50h; mov r2,#1; mov r3,#0; mov r4,#0; djnz r4,.; djnz r3,-6; djnz r2,-10; mov SBUF,#'.'; jnb RI, to the first mov r2; sjmp to itself
DOTS, DOT_S = bytes.fromhex("759850 7a01 7b00 7c00 dcfe dbfa daf6 75992e 3098ee 80fe"), 0.0064
ARP = b"\x08\x06" + bytes(28)		# as long as a request is. On a cable it has 60 bytes
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Cable:
    """rtlsim with a switch, and the computers at the other end of its cable"""

    def __init__(self, rtlsim, d, name, regs=(), args=()):
        image, path = os.path.join(d, name + ".bin"), os.path.join(d, name + ".sock")
        write_image(image, [*SWITCH.items(), *TRAP_BPDU.items(), *OTHER, *regs], DOTS)
        self.p = subprocess.Popen([rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", "--trace-nic", "--print-flows",
                                   "--nic", path, "--nic-port", str(P), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.s = socket.socket(socket.AF_UNIX)
        while self.s.connect_ex(path) and self.p.poll() is None:
            time.sleep(0.01)
        while not self.dots():			# the registers are set
            time.sleep(0.01)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.s.close()
        self.p.kill()
        self.p.communicate()

    def dots(self):
        """How many there are since the last time"""
        return os.read(self.p.stdout.fileno(), 1 << 20).count(b".") if select.select([self.p.stdout], [], [], 0)[0] else 0

    def talk(self, host, dst="ffffffffffff", rest=ARP):
        """A frame from a host, and what rtlsim says has become of it"""
        f = bytes.fromhex(dst) + bytes((2, 0, 0, 0, 0, host)) + rest
        self.s.sendall(len(f).to_bytes(4, "big") + f)
        return self.p.stderr.readline().decode().removeprefix(f"NIC RX p{P} ").strip()

    def known(self):
        """Ends it: {host: (its port, the idle timeout of the flow that knows it, if its end is told)} of the address table"""
        out = self.p.communicate(b"x")[0].decode()
        got = {}
        for line in re.findall("^table=1,.*dl_src=.*", out, re.M):
            port, host, idle = re.search(r"in_port=(\d+)", line), re.search(r"dl_src=02:00:00:00:00:(..)", line), re.search(r"idle_timeout=(\d+),send_flow_rem", line)
            got[int(host[1], 16)] = int(port[1]) - 1, int(idle[1]) if idle else 0
        return got


class Bridge(threading.Thread):
    """The least that rtlsim takes for an Open vSwitch: it says hello, and keeps what it is told"""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.s, self.got = socket.socket(socket.AF_UNIX), b""
        while self.s.connect_ex(path):
            time.sleep(0.01)
        self.s.sendall(struct.pack("!BBHI", 4, 0, 8, 1))		# OpenFlow 1.3
        self.start()

    def run(self):
        while data := self.s.recv(1 << 20):
            self.got += data

    def has(self, host):
        """Of the flows with a host's address, how many it was told to add and to delete"""
        mods = [self.got[m.start():m.start() + int.from_bytes(m[1], "big")] for m in re.finditer(rb"\x04\x0e(..)", self.got, re.S)]		# FLOW_MOD
        does = [m[25] for m in mods if len(m) > 48 and bytes((2, 0, 0, 0, 0, host)) in m]
        return sum(x == 0 for x in does), sum(x in (3, 4) for x in does)


def ages(rtlsim, d, name, ofp=False):
    """Who is known after 1 talked once, 2 all the time, and 3 a moment ago, with an --ageing of 1 s; and with
    --ofp what Open vSwitch had to do with 1 and 2"""
    for n in range(20):
        path = os.path.join(d, f"{name}{n}.ofp")
        with Cable(rtlsim, d, f"{name}{n}", args=["--ageing", "1", *(["--ofp", path] if ofp else [])]) as c:
            bridge = Bridge(path) if ofp else None
            c.dots()
            c.talk(1)
            dots = 0
            while dots * DOT_S < 2.1:		# a second, one more in which it goes, and some
                c.talk(2)
                time.sleep(0.1)
                dots += c.dots()
            end = time.monotonic() + 5
            while ofp and not bridge.has(1)[1] and time.monotonic() < end:
                time.sleep(0.01)
                c.talk(2)
            told = (bridge.has(1), bridge.has(2)) if ofp else ()
            start = time.monotonic()
            c.talk(2)
            c.talk(3)
            known = c.known()
            if time.monotonic() - start < 0.8:
                return known, *told
    return ("the machine was too busy, twenty times",) * (1 + 2 * ofp)


def states(rtlsim, d, state):
    """What becomes of an ARP request and of a BPDU on a port in a state, and who is known then"""
    with Cable(rtlsim, d, f"state{state}", [(STATES, 0xfffff & ~(3 << 2 * P) | state << 2 * P)]) as c:
        return c.talk(1), c.talk(2, "0180c2000000", bytes.fromhex("0026 424203") + bytes(43)), c.known()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-cable-") as d, ThreadPoolExecutor(6) as pool:
        alone = pool.submit(ages, a.rtlsim, d, "alone")
        both = pool.submit(ages, a.rtlsim, d, "both", ofp=True)
        closed, blocking, learning, forwarding = pool.map(lambda state: states(a.rtlsim, d, state), range(4))
        here = P, 0
        known, = alone.result()
        check(known == {2: here, 3: here}, f"--ageing 1: who was silent is gone, also at another port, and who talked is known at the cable's port {known}")
        known, one, two = both.result()
        check(known == {2: here, 3: here, 0x11: (Q, 1)}, f"with --ofp too, and what Open vSwitch has to age out stays until it does {known}")
        check(one[0] == one[1] > 0 and two[0] > 0 == two[1], f"and Open vSwitch gets flows for who talked, and is told when one is forgotten {one} {two}")
        arp, bpdu, no, other = "72B ARP", "68B 0026", "60B dropped: not for the CPU (sys/intake.h)", {0x11: (Q, 300)}
        check(forwarding == (arp, bpdu, {1: here, 2: here, **other}), f"a forwarding port: the CPU gets an ARP request and a BPDU, and both senders are learned {forwarding}")
        check(learning == (no, bpdu, {1: here, 2: here, **other}), f"a learning one: only the BPDU, and both are learned {learning}")
        check(closed == blocking == (no, bpdu, other), f"a closed one, disabled or blocking: only the BPDU, and nobody is learned {closed} {blocking}")
    print("test_cable: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
