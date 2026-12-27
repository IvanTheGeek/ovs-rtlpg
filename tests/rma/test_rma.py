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

And the CPU gets the same by the ways that go around the flows: --control's
nic inject, and --nic.
"""
import argparse, os, socket, subprocess, sys, tempfile, time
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
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def frame(proto, vid=None):
    last, _, rest = FRAMES[proto]
    tag = b"" if vid is None else b"\x81\x00" + vid.to_bytes(2, "big")
    return (bytes((1, 0x80, 0xc2, 0, 0, last)) + b"\x02\0\0\0\0\x01" + tag + bytes.fromhex(rest)).ljust(60, b"\0")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-rma-") as d:
        image = os.path.join(d, "regs.bin")

        def goes(proto, action, regs={}, vid=None, cpu=CPU):
            """Where the frame goes on this switch, but for the chip's own copy"""
            flows = compiled(a.rtlsim, image, {**SWITCH, **({} if action is None else {FRAMES[proto][1]: action}),
                                               **({TRAP_TO: cpu} if cpu else {}), **regs})
            return [x for x in follow(flows, P, f"01:80:c2:00:00:{FRAMES[proto][0]:02x}", vid) if x[0] != "learn"]

        others = {("cpu", 1)} | {(p, None) for p in PORTS if p != P}
        for proto in FRAMES:
            check(set(goes(proto, FORWARD)) == others, f"{proto}, forwarded: to the CPU and the other ports")
            got, to_cpu = goes(proto, FORWARD, BLOCKED), proto == "BPDU"
            check(got == [("cpu", None)] * to_cpu, f"{proto}, forwarded, from a blocked port: {'to the CPU' if to_cpu else 'nowhere'} {got}")
            for what, regs, vid in (("", {}, None), (", with a tag", {}, 1), (", from a blocked port", BLOCKED, None),
                                    (", from a port for tagged frames only", {INGRESS: 1 << 2 * P}, None),
                                    (", from a port that isn't in its VLAN", {VLAN_CTRL: 4, VLAN_FILTER: 0x1f8}, 2)):
                got = goes(proto, TRAP, regs, vid)
                check(got == [("cpu", vid)], f"{proto}, trapped{what}: to the CPU alone, as it came {got}")
            check(goes(proto, TRAP, cpu=None) == goes(proto, DROP) == goes(proto, DROP, BLOCKED) == [],
                  f"{proto}, trapped to no port, or dropped: nowhere")
            got = goes(proto, None)
            check(got == [] if proto == "LACP" else set(got) == others, f"{proto}, after a reset: {'dropped' if proto == 'LACP' else 'forwarded'}")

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

        write_image(image, {**SWITCH, FRAMES["BPDU"][1]: TRAP, TRAP_TO: CPU}, LOOP)
        path = os.path.join(d, "nic.sock")
        p = subprocess.Popen([a.rtlsim, "--image", image, "--board", BOARD, "--cycles", "0", "--quiet", "--trace-nic", "--nic", path,
                              "--nic-port", str(P)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        try:
            s = socket.socket(socket.AF_UNIX)
            while s.connect_ex(path) and p.poll() is None:
                time.sleep(0.01)
            time.sleep(0.2)		# the registers are set
            for proto in FRAMES:
                s.sendall(len(frame(proto)).to_bytes(4, "big") + frame(proto))
            got = []
            for line in p.stderr:
                got.append(line.strip())
                if "88cc" in line:
                    break
            check(got == [f"NIC RX p{P} 68B 0026", f"NIC RX p{P} 72B 88cc"],
                  f"--nic: a BPDU trapped, without a VLAN tag; LACP dropped; LLDP forwarded, with one {got}")
        finally:
            p.kill()
            p.wait()
    print("test_rma: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
