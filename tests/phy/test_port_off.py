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
"""
import argparse, os, socket, struct, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

BOARD = os.path.join(HERE, "../../boards/swgt024_v2_0_unmanaged.json")
P, Q, CAGE = 4, 5, 8			# physical: two copper ports, an SFP cage's
OFF, ON = 0x2858, 0x2058		# the PHYs' register 0xa610 in MMD 31, as RTLPlayground writes it
UP, SPEEDS, CHANGED = 0x63e8, 0x63f0, 0x5f88
SWITCH = {0x4e1c: 0x001001, 0x4e20: 0x001001, 0x4e24: 0x001001, 0x4e28: 0x001001, 0x4e2c: 0x001001,	# PVID 1
          0x5cb8: 1 << 25 | 0x1f8 << 10 | 0x3f8, 0x5cac: 1 << 16 | 3 << 8 | 3,			# VLAN 1 on every port
          0x7848: 0x4ff, 0x785c: 1, 0x7844: 0x7fd, 0x7860: 1}		# the CPU port's rings, receiving and sending on
BROADCAST = b"\xff" * 6 + b"\x02\0\0\0\0\x01" + b"\x88\xb5" + bytes(46)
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


def wait(ms):
    """mov r2,#n; mov r3,#0; mov r4,#0; djnz r4,.; djnz r3,.-2; djnz r2,.-6: 6.4 ms each time round"""
    return bytes((0x7a, max(1, round(ms / 6.4)))) + bytes.fromhex("7b00 7c00 dcfe dbfa daf6")


class Ovs:
    """The switch's end of an OpenFlow 1.3 connection, as far as its ports go"""
    MAC = b"\x02\0\0\0\0"

    def __init__(self, path, p, down):
        self.sock = socket.socket(socket.AF_UNIX)
        while self.sock.connect_ex(path) and p.poll() is None:
            time.sleep(0.01)
        self.sock.settimeout(3)
        self.buf, self.down, self.asked = b"", {q: q in down for q in (P, Q)}, []
        self.send(0)

    def send(self, kind, body=b"", xid=1):
        try:
            self.sock.sendall(struct.pack("!BBHI", 4, kind, 8 + len(body), xid) + body)
        except BrokenPipeError:
            pass			# rtlsim has ended

    def desc(self, p):
        """struct ofp_port: down is OFPPC_PORT_DOWN, and OFPPS_LINK_DOWN with it"""
        return struct.pack("!I4x6s2x16sII24x", p + 1, self.MAC + bytes((p,)), b"port", self.down[p], self.down[p])

    def run(self, seconds):
        """Answer rtlsim, and note what it does to the ports: (port, down)"""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            self.sock.settimeout(left)
            try:
                got = self.sock.recv(65536)
            except TimeoutError:
                break
            except ConnectionResetError:
                got = b""
            if not got:
                break			# rtlsim has ended
            self.buf += got
            while len(self.buf) >= 8 and len(self.buf) >= (n := int.from_bytes(self.buf[2:4], "big")):
                kind, xid, body, self.buf = self.buf[1], int.from_bytes(self.buf[4:8], "big"), self.buf[8:n], self.buf[n:]
                if kind == 18 and body[:2] == b"\0\x0d":		# MULTIPART_REQUEST, PORT_DESC: which ports there are
                    self.send(19, struct.pack("!HH4x", 13, 0) + b"".join(map(self.desc, self.down)), xid)
                elif kind == 16:	# PORT_MOD
                    no, mac, config, mask = struct.unpack_from("!I4x6s2xII", body)
                    if mac != self.MAC + bytes((no - 1,)) or mask != 1:
                        self.asked.append((no - 1, "OVS would refuse this"))
                        continue
                    self.asked.append((no - 1, bool(config & 1)))
                    self.set(no - 1, bool(config & 1))


    def set(self, p, down, gone=False):
        self.down[p] = down
        self.send(12, struct.pack("!B7x", 1 if gone else 2) + self.desc(p))	# PORT_STATUS, deleted or modified


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-phy-") as d:
        image, sock = os.path.join(d, "phy.bin"), os.path.join(d, "s")

        def write_image(program):
            with open(image, "wb") as f:
                f.write(b"\x00\x40" + program)

        write_image(b"\x00\x80\xfd")		# nop, sjmp to the nop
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
            for r in SWITCH.items():
                write(reg_write(*r))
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

        # the image turns the PHY of P off and on, for 0.3 s each
        setup = b"".join(code(reg_write(*r)) for r in SWITCH.items())
        write_image(setup + (loop := code(power(OFF, P)) + wait(300) + code(power(ON, P)) + wait(300)) + bytes((0x80, 256 - len(loop) - 2)))
        with subprocess.Popen([a.rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", "--trace-nic", "--nic", sock,
                               "--nic-port", str(P)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as p:
            s, times = socket.socket(socket.AF_UNIX), []
            while s.connect_ex(sock) and p.poll() is None:
                time.sleep(0.01)
            start = time.monotonic()
            for i in range(60):			# 1.8 s, a frame every 30 ms
                s.sendall(len(BROADCAST).to_bytes(4, "big") + BROADCAST)
                time.sleep(max(0, start + 0.03 * (i + 1) - time.monotonic()))
            p.terminate()
            heard = p.stderr.read().count("NIC RX p4")
        check(15 <= heard <= 45, f"--nic, the port off half of the time: {heard} of 60 frames reach the CPU")

        for down, what, want in (((), "both ports up", True), ((P,), f"port {P} taken down by somebody else", False)):
            with subprocess.Popen([a.rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", "--ofp", sock],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as p:
                ovs = Ovs(sock, p, down)
                try:
                    ovs.run(1.5)
                finally:
                    p.kill()
            seq = [x for _, x in ovs.asked]
            ok = {q for q, _ in ovs.asked} == {P} and len(seq) >= 3 and all(x != y for x, y in zip(seq, seq[1:])) if want else not seq
            check(ok, f"--ofp, {what}: rtlsim {f'takes port {P} down and up in turn' if want else 'leaves it alone'} {ovs.asked[:4]}")

        # off before the switch connects, until a character comes: mov SCON,#50h; jnb RI,.; sjmp to itself, the end
        write_image(code(power(OFF, P)) + bytes.fromhex("759850 3098fd 80fe"))
        for gone, want, what in ((False, [[True], [True], [False]], "down again when somebody brings it up, and up when rtlsim ends"),
                                 (True, [[True], [], []], "and then removed: left alone")):
            with subprocess.Popen([a.rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", "--ofp", sock],
                                  stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as p:
                ovs, steps = Ovs(sock, p, ()), []
                try:
                    for act in (lambda: None, lambda: ovs.set(P, gone, gone), lambda: p.stdin.write(b"x") and p.stdin.flush()):
                        act()
                        ovs.run(0.4)
                        steps.append([x for _, x in ovs.asked])
                        ovs.asked.clear()
                finally:
                    p.kill()
            check(steps == want, f"--ofp, port {P} off from the start: taken down, {what} {steps}")
    print("test_port_off: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
