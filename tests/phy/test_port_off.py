#!/usr/bin/env python3
"""test_port_off.py - a port whose PHY the firmware switches off has no link, without a firmware.

    tests/phy/test_port_off.py [--rtlsim build/rtlsim]

The test writes the PHYs' power bit as a firmware does. Then:
- the port's link is gone from the registers, as if its cable was pulled, and
  the firmware is told; it is back once the PHY is on again, if the cable is;
- a frame doesn't come in there, and the CPU's don't go out;
- a port of an SFP cage has no PHY, so nothing changes there;
- with --nic, the wire is dead while the port is off;
- with --ofp, the port is taken down on the switch, which then tells the
  peer, and up again later, or when rtlsim ends. A port that was down before
  stays as it is, and so does one that isn't switched off. The test stands in
  for Open vSwitch.

There the image switches the port at each character that it is sent, and says
when it has. The test waits for that, and never for a time to pass: on a busy
machine rtlsim can stand still for longer than any that would do.
"""
import argparse, contextlib, fcntl, os, re, select, socket, struct, subprocess, sys, tempfile, termios, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

BOARD = os.path.join(HERE, "../../boards/swgt024_v2_0_unmanaged.json")
P, Q, CAGE = 4, 5, 8			# physical: two copper ports, an SFP cage's
OFF, ON = 0x2858, 0x2058		# the PHYs' register 0xa610 in MMD 31, as RTLPlayground writes it
UP, SPEEDS, CHANGED = 0x63e8, 0x63f0, 0x5f88
SWITCH = {**{0x50c0 + 4 * p: 0x3f8 for p in range(3, 9)},		# isolation: each may send to all
          0x4e1c: 0x001001, 0x4e20: 0x001001, 0x4e24: 0x001001, 0x4e28: 0x001001, 0x4e2c: 0x001001,	# PVID 1
          0x5cb8: 1 << 25 | 0x1f8 << 10 | 0x3f8, 0x5cac: 1 << 16 | 3 << 8 | 3,			# VLAN 1 on every port
          0x7848: 0x4ff, 0x785c: 1, 0x7844: 0x7fd, 0x7860: 1}		# the CPU port's rings, receiving and sending on
CAGES_ON = 0x7b20, 0x35a		# the cages' SerDes, set for 10G modules
BROADCAST = b"\xff" * 6 + b"\x02\0\0\0\0\x01" + b"\x88\xb5" + bytes(46)
HALT = b"\x80\xfe"			# sjmp to itself, which ends rtlsim
DEAF = 1 << 2 | 1 << 5			# OFPPC_NO_RECV and OFPPC_NO_FWD: the port has its link, and passes nothing
PATIENCE = 60				# seconds, for what takes far less on any machine
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def reg_write(addr, val):
    """The SFRs a firmware writes for a switch register, in order (src/sys/switch_core.h)"""
    return list(zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))


def power(val, *phys):
    """... and for the PHYs' power, all in one write"""
    mask = sum(1 << p for p in phys)
    return list(zip((0xc2, 0xc3, 0xc4, 0xc5, 0xa6, 0xa7, 0xa0), (0xa6, 0x10, 31 << 3 | mask >> 8, mask & 0xff, val >> 8, val & 0xff, 11)))


def code(writes):
    """mov SFR,#value for each"""
    return b"".join(bytes((0x75, s, v)) for s, v in writes)


def write_image(path, first, *steps):
    """An image that does the first part and says so, a dot out of its UART, and then the steps, round and round: the next one, and a
    dot, each time that it is sent a character"""
    say, program = code([(0x99, ord("."))]), code([(0x98, 0x50)]) + first		# SBUF; SCON: the UART receives
    loop = len(program + say).to_bytes(2, "big")
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + program + b"".join(say + bytes.fromhex("3098fd c298") + s for s in steps) + say + b"\x02" + loop)	# jnb RI,.; clr RI; ljmp


@contextlib.contextmanager
def firmware(rtlsim, image, *args):
    """rtlsim with such an image, once that has done the first part, and a function that has it do the next step"""
    with subprocess.Popen([rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", *args],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0) as p:
        def done():
            if not select.select([p.stdout], [], [], PATIENCE)[0] or p.stdout.read(1) != b".":
                raise RuntimeError("the image doesn't say that it is done")

        def step():
            p.stdin.write(b"x")
            done()
        try:
            done()
            yield p, step
        finally:
            p.kill()


class Ovs:
    """The switch's end of an OpenFlow 1.3 connection, as far as its ports go"""
    MAC = b"\x02\0\0\0\0"

    def __init__(self, path, down=(), ports=(P, Q)):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(PATIENCE)
        self.sock.connect(path)
        self.buf, self.down, self.asked = b"", {q: q in down for q in ports}, []
        self.send(0)

    def send(self, kind, body=b"", xid=1):
        try:
            self.sock.sendall(struct.pack("!BBHI", 4, kind, 8 + len(body), xid) + body)
        except BrokenPipeError:
            pass			# rtlsim has ended

    def desc(self, p):
        """struct ofp_port: down is OFPPC_PORT_DOWN, and OFPPS_LINK_DOWN with it"""
        return struct.pack("!I4x6s2x16sII24x", p + 1, self.MAC + bytes((p,)), b"port", self.down[p], self.down[p] & 1)

    def sync(self):
        """Answer rtlsim until it has nothing more to say. Returns what it did to the ports: [(port, down)], where down can be "deaf", too"""
        for _ in range(3):		# it asks which ports there are, then does something to one, and is told that it is done
            self.send(2)		# ECHO_REQUEST: the reply comes after all that it does for what it was sent before
            self.take()
        asked, self.asked = self.asked, []
        return asked

    def take(self):
        """Take what it sends, up to an ECHO_REPLY, or its end"""
        kind = None
        while kind != 3:
            while len(self.buf) < 8 or len(self.buf) < int.from_bytes(self.buf[2:4], "big"):
                try:
                    got = self.sock.recv(65536)
                except ConnectionResetError:
                    got = b""
                if not got:
                    return
                self.buf += got
            n = int.from_bytes(self.buf[2:4], "big")
            kind, xid, body, self.buf = self.buf[1], int.from_bytes(self.buf[4:8], "big"), self.buf[8:n], self.buf[n:]
            if kind == 18 and body[:2] == b"\0\x0d":		# MULTIPART_REQUEST, PORT_DESC: which ports there are
                self.send(19, struct.pack("!HH4x", 13, 0) + b"".join(map(self.desc, self.down)), xid)
            elif kind == 16:	# PORT_MOD
                no, mac, config, mask = struct.unpack_from("!I4x6s2xII", body)
                if mac != self.MAC + bytes((no - 1,)) or mask & ~(1 | DEAF) or config & ~mask:
                    self.asked.append((no - 1, "OVS would refuse this"))
                    continue
                now = self.down[no - 1] & ~mask | config
                self.asked.append((no - 1, {0: False, 1: True, DEAF: "deaf"}.get(now, f"config {now:#x}")))
                self.set(no - 1, now)

    def set(self, p, down, gone=False):
        self.down[p] = down
        self.send(12, struct.pack("!B7x", 1 if gone else 2) + self.desc(p))	# PORT_STATUS, deleted or modified


def port_mods(rtlsim, image, sock, *args, down=(), ports=(P, Q)):
    """What rtlsim does to the ports of a switch, of which some are down: when it connects, and at each of four steps of the image"""
    with firmware(rtlsim, image, "--ofp", sock, *args) as (_, step):
        ovs = Ovs(sock, down, ports)
        got = [ovs.sync()]
        for _ in range(4):
            step()
            got.append(ovs.sync())
    return got


def wire(rtlsim, image, sock, port, *args):
    """Six frames in on --nic, each a byte longer than the one before, and a step of the image between them. What rtlsim says, and which the CPU got"""
    with firmware(rtlsim, image, "--trace-nic", "--nic", sock, "--nic-port", str(port), *args) as (p, step):
        s = socket.socket(socket.AF_UNIX)
        s.connect(sock)
        for i in range(6):
            if i:
                step()
            f = BROADCAST + bytes(i)
            s.sendall(len(f).to_bytes(4, "big") + f)
            end = time.monotonic() + PATIENCE
            while fcntl.ioctl(s, termios.TIOCOUTQ, bytes(4)) != bytes(4) and time.monotonic() < end:		# rtlsim hasn't read it yet
                time.sleep(0.001)
        step()
        p.kill()
        said = p.stderr.read()
    return said, [int(n) - 12 - len(BROADCAST) for n in re.findall(rb"NIC RX p%d (\d+)B" % port, said)]		# they get two tags of 12 bytes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-phy-") as d:
        image, sock = os.path.join(d, "phy.bin"), os.path.join(d, "s")
        write_image(image, b"".join(code(reg_write(*r)) for r in SWITCH.items()), code(power(OFF, P)), code(power(ON, P)))
        with Sim(image, board=BOARD, rtlsim=a.rtlsim, args=["--quiet"]) as sim:
            def write(writes):
                for s, v in writes:
                    sim.poke(f"s:{s:#x}", [v])

            def reg(addr):
                write(zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
                return int.from_bytes(b"".join(sim.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

            def links():
                """The ports with a link, their speeds, and the changes since the last time"""
                up, speeds, changed = reg(UP), reg(SPEEDS), reg(CHANGED)
                write(reg_write(CHANGED, 0x3ff))
                return ([p for p in range(10) if up >> (16 + p if p < 8 else p) & 1], speeds >> 4 * P & 15, [p for p in range(10) if changed >> p & 1])

            def cpu_sends():
                """A broadcast of the CPU's: the ports it leaves by"""
                at = 0x8000 | (reg(0x7890) & 0x7ff) * 8
                sim.poke("x:0x100", bytes((0, 0, 0, 0, len(BROADCAST), 0, 0, 0)) + BROADCAST)
                write(zip(range(0xb3, 0xb8), (0x00, 0x01, at & 0xff, at >> 8, 9)))
                write(reg_write(0x7850, 1))
                return sorted(p for _, p, _ in sim.nic_read())
            for r in *SWITCH.items(), CAGES_ON:
                write(reg_write(*r))
            sim.sfp(1, bytes(256))
            sim.nic_capture()
            sim.link(P, speed="2g5")
            sim.link(Q)
            sim.link(CAGE)
            links()
            write(power(OFF, P, CAGE))
            got = links()
            check(got == ([Q, CAGE], 0, [P]), f"port {P}'s PHY off, and the cage's, which has none: port {P} alone loses its link, and the firmware is told {got}")
            got = sim.nic_inject(P, BROADCAST), sim.nic_inject(Q, BROADCAST), cpu_sends()
            check(got == (False, True, [Q, CAGE]), f"no frame comes in on port {P}, and the CPU's don't go out there {got}")
            write(power(ON, P, CAGE))
            got = links(), sim.nic_inject(P, BROADCAST), cpu_sends()
            check(got == (([P, Q, CAGE], 5, [P]), True, [P, Q, CAGE]), f"on again: the link is back, at its speed, and frames pass {got}")
            write(power(ON, P))
            got = links()
            check(got[2] == [], f"on once more: nothing changes {got}")
            write(power(OFF, P))
            sim.link(P, False)
            links()
            write(power(ON, P))
            got = links()
            check(got == ([Q, CAGE], 0, []), f"its cable pulled while it was off: no link when it is on {got}")
            write(power(OFF, P))
            sim.link(P)
            got = links()
            check(got == ([Q, CAGE], 0, []), f"a cable plugged in while it is off: no link {got}")
            write(power(ON, P))
            got = links()
            check(got == ([P, Q, CAGE], 2, [P]), f"and one when it is on {got}")

        _, heard = wire(a.rtlsim, image, sock, P)		# the port is on, off, on ...
        check(heard == [0, 2, 4], f"--nic, a frame while the port is on, one while it is off, and so on: of 0 to 5, the CPU gets {heard}")

        took = [[(P, True)], [(P, False)]]
        for down, what, want in (((), f"both ports up: rtlsim takes port {P} down and up in turn", [[], *took, *took]),
                                 ((P,), f"port {P} taken down by somebody else: rtlsim leaves it alone", [[]] * 5)):
            got = port_mods(a.rtlsim, image, sock, down=down)
            check(got == want, f"--ofp, {what} {got}")

        write_image(image, code(power(OFF, P)), HALT)		# off before the switch connects; a character ends rtlsim
        for then, want, what in (([(False, False)], [*took[:1] * 2, *took[1:]], "down again when somebody brings it up, and up when rtlsim ends"),
                                 ([(True, True)], [*took[:1], [], []], "and then removed: left alone"),
                                 ([(True, True), (True, False)], [*took[:1], [], []], "removed, and there again, taken down by somebody else: left alone")):
            with firmware(a.rtlsim, image, "--ofp", sock) as (p, _):
                ovs = Ovs(sock)
                got = [ovs.sync()]
                for down, gone in then:
                    ovs.set(P, down, gone)
                got.append(ovs.sync())
                p.stdin.write(b"x")
                end = p.wait(PATIENCE), os.path.exists(sock)
                got.append(ovs.sync())
            check(got == want, f"--ofp, port {P} off from the start: taken down, {what} {got}")
            check(end == (0, False), f"... it ends with exit code 0, and its socket is gone {end}")
    print("test_port_off: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
