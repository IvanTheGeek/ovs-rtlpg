#!/usr/bin/env python3
"""test_rma.py - the reserved multicast addresses (src/sys/rma.h), without a firmware.

    tests/rma/test_rma.py [--rtlsim build/rtlsim]

BPDUs, LACP and LLDP each have an address of their own, for which the chip has
an action: forward, trap or drop. The image sets registers as a firmware does.
The test follows a frame through the flows that rtlsim compiles from them
(--print-flows), on a switch with VLAN 1 on every port:

- forwarded, it goes to the CPU and the other ports, as any multicast does;
- trapped, it goes to the CPU alone, as it came in, with a tag or without; from
  a port that takes tagged frames only, or that isn't in the frame's VLAN, too;
- trapped while no register names the CPU's port, or dropped: nowhere;
- from a blocked port, a BPDU goes to the CPU, the other two nowhere.

And the CPU gets the same by the ways that go around the flows: --control's
nic inject, and --nic.
"""
import argparse, os, re, socket, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Sim

BOARD = os.path.join(HERE, "../../boards/swgt024_v2_0_unmanaged.json")
PORTS, CPU = range(3, 9), 9			# physical; P is the one the frames come in on
P = 4
# a protocol: its address's last byte, that one's register, what follows the source MAC
FRAMES = {"BPDU": (0x00, 0x4ecc, "0026424203"), "LACP": (0x02, 0x4ed4, "8809010114"), "LLDP": (0x0e, 0x4ee8, "88cc020704")}
FORWARD, TRAP, DROP = 0x00, 0x10, 0x20
TRAP_TO, INGRESS, VLAN_CTRL, VLAN_FILTER, STATES = 0x6724, 0x4e10, 0x4e14, 0x4e18, 0x5310
BLOCKED = {STATES: 0xfffff & ~(2 << 2 * P)}	# P 01, the others 11
SWITCH = {**{0x50c0 + 4 * p: 0x3f8 for p in PORTS},		# every port may send to every other and the CPU
          **{0x4e1c + 4 * i: 0x001001 for i in range(5)},	# PVID 1
          0x5cb8: 1 << 25 | 0x1f8 << 10 | 0x3f8, 0x5cac: 1 << 16 | 3 << 8 | 3,	# VLAN 1, on the front ports untagged
          0x7848: 0x4ff, 0x785c: 1}		# the CPU port's ring, and reception on
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def sfrs(addr, val):
    """a switch register, as the firmware writes one (sys/switch_core.h)"""
    return zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3))


HALT, LOOP = b"\x80\xfe", b"\x00\x80\xfd"	# sjmp to itself, which ends rtlsim; nop, sjmp to the nop


def write_image(path, regs, end):
    """mov SFR,#value for each write, then the end"""
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + b"".join(bytes((0x75, s, v)) for r in regs.items() for s, v in sfrs(*r)) + end)


def frame(proto, vid=None):
    last, _, rest = FRAMES[proto]
    tag = b"" if vid is None else b"\x81\x00" + vid.to_bytes(2, "big")
    return (bytes((1, 0x80, 0xc2, 0, 0, last)) + b"\x02\0\0\0\0\x01" + tag + bytes.fromhex(rest)).ljust(60, b"\0")


def follow(flows, proto, vid):
    """The frame in on P: who gets it, and with which VID (None: no tag). "learn" is the chip's own copy."""
    dst, meta, table, got = f"01:80:c2:00:00:{FRAMES[proto][0]:02x}", 0, 0, []

    def matches(field, want):
        value, _, mask = want.partition("/")
        if field == "vlan_vid":
            return (0 if vid is None else 0x1000 | vid) & int(mask or "0x1fff", 0) == int(value, 0)
        if field == "metadata":
            return meta & int(mask, 0) == int(value, 0)
        return {"in_port": str(P + 1), "dl_dst": dst}.get(field) == want	# no IP, no RLDP: no other field matches
    while table is not None:
        hit = max((f for f in flows if f[0] == table and all(matches(*m) for m in f[2])), key=lambda f: f[1], default=(0, 0, [], []))
        for a in hit[3]:
            kind, _, arg = a.partition(":")
            if kind == "CONTROLLER":
                got.append(("learn" if table == 1 else "cpu", vid))
            elif kind == "output" and int(arg) != P + 1:
                got.append((int(arg) - 1, vid))
            elif kind in ("push_vlan", "pop_vlan"):
                vid = 0 if kind == "push_vlan" else None
            elif kind == "set_field":
                vid = int(arg.split("->")[0]) & 0xfff
            elif kind == "write_metadata":
                value, mask = (int(x, 0) for x in arg.split("/"))
                meta = meta & ~mask | value
        table = next((int(a[11:]) for a in hit[3] if a.startswith("goto_table:")), None)
    return got


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-rma-") as d:
        image = os.path.join(d, "regs.bin")

        def goes(proto, action, regs={}, vid=None, cpu=CPU):
            """Where the frame goes on this switch"""
            write_image(image, {**SWITCH, FRAMES[proto][1]: action, **({TRAP_TO: cpu} if cpu else {}), **regs}, HALT)
            out = subprocess.run([a.rtlsim, "--image", image, "--board", BOARD, "--print-flows", "--quiet"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True).stdout
            flows = re.findall(r"^table=(\d+),priority=(\d+)(.*) actions=(.*)$", out, re.M)
            return follow([(int(t), int(p), [x.split("=") for x in m.split(",")[1:]], acts.split(",")) for t, p, m, acts in flows], proto, vid)

        others = sorted(set(PORTS) - {P})
        for proto in FRAMES:
            got = goes(proto, FORWARD)
            check(sorted(x for x, _ in got if x in PORTS) == others and ("cpu", 1) in got,
                  f"{proto}, forwarded: to the CPU and the other ports")
            for vid in (None, 1):
                got = goes(proto, TRAP, vid=vid)
                check(got == [("learn", 1), ("cpu", vid)],
                      f"{proto}, trapped, {'with' if vid else 'without'} a tag: to the CPU alone, as it came, its source learned {got}")
            for what, regs, vid in (("a port for tagged frames only", {INGRESS: 1 << 2 * P}, None),
                                    ("a port that isn't in its VLAN", {VLAN_CTRL: 4, VLAN_FILTER: 0x1f8}, 2)):
                got = goes(proto, TRAP, regs, vid)
                check(got == [("cpu", vid)] and goes(proto, FORWARD, regs, vid) == [],
                      f"{proto}, from {what}: trapped, to the CPU; forwarded, nowhere {got}")
            check(goes(proto, TRAP, cpu=None) == [] and goes(proto, DROP) == [] and goes(proto, DROP, BLOCKED) == [],
                  f"{proto}, trapped to no port, or dropped: nowhere")
            got, to_cpu = goes(proto, TRAP, BLOCKED), proto == "BPDU"
            check(got == [("cpu", None)] * to_cpu, f"{proto}, trapped, from a blocked port: {'to the CPU' if to_cpu else 'nowhere'} {got}")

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
                came, tagged = rest.ljust(24, "0"), ("81000001" + rest).ljust(24, "0")
                got = [cpu_gets(proto)]
                reg(r, TRAP)
                got.append(cpu_gets(proto))
                reg(TRAP_TO, CPU)
                got += [cpu_gets(proto), cpu_gets(proto, 1)]
                reg(STATES, BLOCKED[STATES])
                got.append(cpu_gets(proto))
                reg(STATES, 0xfffff)
                reg(r, DROP)
                got.append(cpu_gets(proto))
                reg(TRAP_TO, 0xf)
                check(got == [tagged, None, came, tagged, came if proto == "BPDU" else None, None],
                      f"{proto}, nic inject: forwarded, trapped to no port, trapped, with a tag, from a blocked port, dropped {got}")

        write_image(image, {**SWITCH, FRAMES["BPDU"][1]: TRAP, FRAMES["LACP"][1]: DROP, TRAP_TO: CPU}, LOOP)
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
