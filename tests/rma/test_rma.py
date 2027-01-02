#!/usr/bin/env python3
"""test_rma.py - the reserved multicast addresses (src/sys/rma.h), without a firmware.

    tests/rma/test_rma.py [--rtlsim build/rtlsim]

BPDUs, LACP and LLDP each have an address of their own, for which the chip has
an action: forward, trap or drop. The test sets the registers as a firmware
does and follows a frame through the flows that rtlsim makes of them
(tests/flows.py):

- forwarded, it goes to the CPU and the other ports, as any multicast does;
  from a blocked port only a BPDU does, to the CPU;
- trapped, it goes to the CPU alone, as it came in, with a tag or without; also
  from a blocked port, from one that takes tagged frames only, and from one
  that isn't in the frame's VLAN;
- trapped while no register names the CPU's port, or dropped: nowhere. LACP's
  frames are dropped until a firmware says otherwise.

Whatever becomes of it, the switch learns who sent it, in the frame's VLAN, as an
RTL8372 does; but not from a port that is disabled or blocked, nor where the port
takes no other frame with that tag. Once it is known, no more copy is made for that.

And the CPU gets the same by the ways that go around the flows: --control's
nic inject, which learns too, and --nic. The flows as Open vSwitch gets them
have the two actions of its own that this takes.
"""
import argparse, contextlib, os, socket, struct, subprocess, sys, tempfile, threading
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from flows import BOARD, CPU, LOOP, PORTS, SWITCH, compiled, follow, sfrs, write_image
from rtlsim_ctl import Sim

P = 4			# physical: the port the frames come in on
# a protocol: its address's last byte, that one's register, what follows the source MAC
FRAMES = {"BPDU": (0x00, 0x4ecc, "0026424203"), "LACP": (0x02, 0x4ed4, "8809010114"), "LLDP": (0x0e, 0x4ee8, "88cc020704")}
FORWARD, TRAP, DROP = 0x00, 0x10, 0x20
TRAP_TO, INGRESS, VLAN_CTRL, VLAN_FILTER, STATES = 0x6724, 0x4e10, 0x4e14, 0x4e18, 0x5310
BLOCKED = {STATES: 0xfffff & ~(2 << 2 * P)}	# P 01, the others 11
SENDER = "02:00:00:00:00:01"
KNOWN = [(0x5cb8, 0x00000001), (0x5cbc, (P & 3) << 30 | 1 << 29 | 1 << 16 | 0x0200), (0x5cc0, 7 << 2 | P >> 2), (0x5cac, 4 << 8 | 3)]	# on P, in VLAN 1
ECHO_REQUEST = struct.pack("!BBHI", 4, 2, 8, 1)		# OpenFlow 1.3's
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def frame(proto, vid=None, src=SENDER):
    last, _, rest = FRAMES[proto]
    tag = b"" if vid is None else b"\x81\x00" + vid.to_bytes(2, "big")
    return (bytes((1, 0x80, 0xc2, 0, 0, last)) + bytes.fromhex(src.replace(":", "")) + tag + bytes.fromhex(rest)).ljust(60, b"\0")


@contextlib.contextmanager
def switch(rtlsim, image, regs, *args):
    """rtlsim with these registers, once they are set: the image says so, with a dot out of its UART. It is stopped after
    a minute, far more than any machine needs, so that nothing here waits for ever for what a fault keeps away"""
    write_image(image, regs, b"\x75\x99." + LOOP)
    with subprocess.Popen([rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", *args],
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as p:
        stop = threading.Timer(60, p.kill)
        stop.start()
        try:
            if p.stdout.read(1) != ".":
                raise RuntimeError("the image doesn't say that the registers are set")
            yield p
        finally:
            stop.cancel()
            p.kill()


def on_the_wire(rtlsim, image, regs, path, priority):
    """The actions of the flows with a priority in table 0, by the last byte of their address, as Open vSwitch gets them"""
    got, buf, replies = {}, b"", 0
    with switch(rtlsim, image, regs, "--ofp", path), socket.socket(socket.AF_UNIX) as s:
        s.connect(path)
        s.sendall(struct.pack("!BBHI", 4, 0, 8, 1) + ECHO_REQUEST)		# OpenFlow 1.3's hello
        while replies < 2:		# it installs flows once it has read what is there: all of them come before its second reply
            if not (new := s.recv(65536)):
                raise RuntimeError("rtlsim closed the connection")
            buf += new
            while len(buf) >= 8 and len(buf) >= (n := int.from_bytes(buf[2:4], "big")):
                kind, b, buf = buf[1], buf[8:n], buf[n:]
                if kind == 3:		# an ECHO_REPLY
                    replies += 1
                    s.sendall(ECHO_REQUEST)
                if kind == 4 and b[4:8] == b"\0\0\x08\xfd":		# a message in a bundle: a whole FLOW_MOD
                    kind, b = b[17], b[24:]
                at = 40 + (int.from_bytes(b[42:44], "big") + 7) // 8 * 8		# behind the match
                if kind == 14 and b[16:18] == b"\0\0" and int.from_bytes(b[22:24], "big") == priority:		# FLOW_MOD: table 0, an add
                    got[b[b.index(b"\x01\x80\xc2") + 5]] = b[at + 8:].hex()		# one instruction, apply-actions
    return got


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-rma-") as d:
        image = os.path.join(d, "regs.bin")

        def way(proto, action, regs={}, vid=None, cpu=CPU, more=()):
            """All that this switch does with the frame"""
            flows = compiled(a.rtlsim, image, [*{**SWITCH, **({} if action is None else {FRAMES[proto][1]: action}),
                                                 **({TRAP_TO: cpu} if cpu else {}), **regs}.items(), *more])
            return follow(flows, P, f"01:80:c2:00:00:{FRAMES[proto][0]:02x}", vid, src=SENDER)

        def goes(*frame, **how):
            """Where the frame goes, but for the chip's own copy"""
            return [x for x in way(*frame, **how) if x[0] != "learn"]

        def learned(*frame, **how):
            """The VLANs in which the chip learns its source"""
            return [vid for who, vid in way(*frame, **how) if who == "learn"]

        others = {("cpu", 1)} | {(p, None) for p in PORTS if p != P}
        for proto in FRAMES:
            check(set(goes(proto, FORWARD)) == others, f"{proto}, forwarded: to the CPU and the other ports")
            got, to_cpu = goes(proto, FORWARD, BLOCKED), proto == "BPDU"
            check(got == [("cpu", None)] * to_cpu, f"{proto}, forwarded, from a blocked port: {'to the CPU' if to_cpu else 'nowhere'} {got}")
            FROM_TAGGED, NOT_IN_IT = {INGRESS: 1 << 2 * P}, {VLAN_CTRL: 4, VLAN_FILTER: 0x1f8}
            for what, regs, vid in (("", {}, None), (", with a tag", {}, 1), (", with a priority tag", {}, 0), (", from a blocked port", BLOCKED, None),
                                    (", from a port for tagged frames only", FROM_TAGGED, None),
                                    (", from a port that isn't in its VLAN", NOT_IN_IT, 2)):
                got = goes(proto, TRAP, regs, vid)
                check(got == [("cpu", vid)], f"{proto}, trapped{what}: to the CPU alone, as it came {got}")
            check(goes(proto, TRAP, cpu=None) == goes(proto, DROP) == goes(proto, DROP, BLOCKED) == [],
                  f"{proto}, trapped to no port, or dropped: nowhere")
            got = goes(proto, None)
            check(got == [] if proto == "LACP" else set(got) == others, f"{proto}, after a reset: {'dropped' if proto == 'LACP' else 'forwarded'}")

            fates = {"forwarded": (FORWARD, CPU), "trapped": (TRAP, CPU), "trapped to no port": (TRAP, None), "dropped": (DROP, CPU)}
            got = {f: [learned(proto, act, vid=v, cpu=cpu) for v in (None, 0, 1, 2)] for f, (act, cpu) in fates.items()}
            check(all(x == [[1], [1], [1], [2]] for x in got.values()),
                  f"{proto}, {', '.join(fates)}: its source is learned, in the port's VLAN without a tag or with a priority tag, else in the tag's {got}")
            got = {f: [learned(proto, act, {STATES: 0xfffff & ~(3 << 2 * P) | state << 2 * P}, cpu=cpu) for state in range(3)]
                   + [learned(proto, act, FROM_TAGGED, cpu=cpu), learned(proto, act, NOT_IN_IT, 2, cpu)] for f, (act, cpu) in fates.items()}
            check(all(x == [[], [], [1], [], []] for x in got.values()),
                  f"{proto}: not from a port that is disabled or blocked, but from one in the learning state; not from one that takes no other frame like it {got}")
            got = {f: way(proto, act, cpu=cpu, more=KNOWN) for f, (act, cpu) in fates.items()}
            check(set(got.pop("forwarded")) == others and got == {"trapped": [("cpu", None)], "trapped to no port": [], "dropped": []},
                  f"{proto}, from a known source: no copy to learn it from, else the same {got}")

        # around the flows: what the CPU finds in its ring behind the MACs, the CPU tag cut out
        write_image(image, {}, LOOP)
        with Sim(image, board=BOARD, rtlsim=a.rtlsim, args=["--quiet"]) as sim:
            def reg(addr, val):
                for s, v in sfrs(addr, val):
                    sim.poke(f"s:{s:#x}", [v])

            def cpu_gets(proto, vid=None):
                if not sim.nic_inject(P, frame(proto, vid)):
                    return None
                for s, v in zip((0xa2, 0xa3, 0xa0), (0x78, 0x7c, 1)):		# CPU_RX_CURR_PKT
                    sim.poke(f"s:{s:#x}", [v])
                at = int.from_bytes(sim.peek("s:0xa6", 1) + sim.peek("s:0xa7", 1), "big") * 8
                for s, v in zip(range(0xb3, 0xb8), (0x00, 0x01, at & 0xff, at >> 8, 5)):	# 40 bytes to xdata 0x100
                    sim.poke(f"s:{s:#x}", [v])
                got = sim.peek("x:0x100", 40)
                reg(0x784c, 1)		# the frame is read
                return got[28:].hex() if got[20:28] == bytes((0x88, 0x99, 4, 0, 0, 0, 0, P)) else "no CPU tag: " + got.hex()
            sim.link(P)
            for r in SWITCH.items():
                reg(*r)
            for proto, (_, r, rest) in FRAMES.items():
                came, tagged, got = rest.ljust(24, "0"), ("81000001" + rest).ljust(24, "0"), []
                for writes, vid in (({r: FORWARD}, None), ({r: TRAP}, None), ({TRAP_TO: CPU}, None), ({}, 1), ({r: DROP}, None)):
                    for w in writes.items():
                        reg(*w)
                    got.append(cpu_gets(proto, vid))
                reg(TRAP_TO, 0xf)
                check(got == [tagged, None, came, tagged, None],
                      f"{proto}, nic inject: forwarded, trapped to no port, trapped, with a tag, dropped {got}")

            def table():
                """The sources that the switch has learned: {the last byte: (port, VLAN)}"""
                rows = [[int(w, 16) for w in l.split()] for l in sim.block("table dump l2")]
                return {a & 0xff: (b >> 30 | (c & 3) << 2, b >> 16 & 0xfff) for _, a, b, c in rows if a & 0xffff00 == 0xaa00}
            sent, blocked = {}, []
            for state, frames in ((0xfffff, sent), (BLOCKED[STATES], blocked)):
                reg(STATES, state)
                for proto, (last, r, _) in FRAMES.items():
                    for action, to in ((FORWARD, CPU), (TRAP, CPU), (TRAP, 0xf), (DROP, CPU)):
                        reg(r, action)
                        reg(TRAP_TO, to)
                        for vid in None, 2:
                            n = len(sent) + len(blocked) + 1
                            sim.nic_inject(P, frame(proto, vid, f"02:00:00:00:aa:{n:02x}"))
                            if frames is sent:
                                sent[n] = P, vid or 1
                            else:
                                blocked.append(n)
            check(len(sent) == len(blocked) == 24 and table() == sent,
                  f"nic inject: the sources of {len(sent)} frames, forwarded, trapped or dropped, are learned, and none of {len(blocked)} from a blocked port "
                  f"{sorted(set(sent) - set(table()))} {sorted(set(table()) - set(sent))}")

        trap = {**SWITCH, FRAMES["BPDU"][1]: TRAP, TRAP_TO: CPU}
        got = on_the_wire(a.rtlsim, image, trap, os.path.join(d, "ofp.sock"), 270)
        # as Open vSwitch has them: load:0x1->OXM_OF_METADATA[14], resubmit(,0)
        then = "ffff 0018 00002320 0007 0380 80000408 0000000000000001 ffff 0010 00002320 000e fff8 00 000000".replace(" ", "")
        check(got == {0x00: "00000010fffffffdffff000000000000" + then, 0x02: then},
              f"--ofp: a trapped BPDU to the controller, a dropped LACP frame not, and both once more through the tables {got}")

        path = os.path.join(d, "nic.sock")
        with switch(a.rtlsim, image, trap, "--trace-nic", "--nic", path, "--nic-port", str(P)) as p, socket.socket(socket.AF_UNIX) as s:
            s.connect(path)
            for proto in FRAMES:
                s.sendall(len(frame(proto)).to_bytes(4, "big") + frame(proto))
            got = []
            for line in p.stderr:
                got.append(line.strip())
                if "88cc" in line:
                    break
        check(got == [f"NIC RX p{P} 68B 0026", f"NIC RX p{P} 60B dropped: not for the CPU (sys/intake.h)", f"NIC RX p{P} 72B 88cc"],
              f"--nic: a BPDU trapped, without a VLAN tag; LACP dropped; LLDP forwarded, with one {got}")
    print("test_rma: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
