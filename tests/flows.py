"""flows.py - a switch set up through its registers alone, and where rtlsim's flows take a frame.

For tests without a firmware. write_image() makes an image that writes registers
as a firmware does; compiled() is what rtlsim compiles them to (--print-flows),
and follow() takes a frame through that. SWITCH is a plain switch: VLAN 1 on
every port of BOARD, untagged, each may send to every other and the CPU.
"""
import os, re, subprocess

BOARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../boards/swgt024_v2_0_unmanaged.json")
PORTS, CPU = range(3, 9), 9			# physical
SWITCH = {**{0x50c0 + 4 * p: 0x3f8 for p in PORTS},		# isolation: who may send where
          **{0x4e1c + 4 * i: 0x001001 for i in range(5)},	# PVID 1
          0x5cb8: 1 << 25 | 0x1f8 << 10 | 0x3f8, 0x5cac: 1 << 16 | 3 << 8 | 3,	# the VLAN table's entry 1
          0x7848: 0x4ff, 0x785c: 1}		# the CPU port's ring, and reception on
HALT, LOOP = b"\x80\xfe", b"\x00\x80\xfd"	# sjmp to itself, which ends rtlsim; nop, sjmp to the nop


def sfrs(addr, val):
    """The SFRs a firmware writes for a switch register, in order (src/sys/switch_core.h)"""
    return zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3))


def write_image(path, regs, end):
    """mov SFR,#value for each write, then the end. regs: a dict, or pairs where a register is written twice"""
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + b"".join(bytes((0x75, s, v)) for r in (regs.items() if isinstance(regs, dict) else regs)
                                       for s, v in sfrs(*r)) + end)


def compiled(rtlsim, image, regs):
    """The flows for these registers: [(table, priority, match fields, actions)]"""
    write_image(image, regs, HALT)
    out = subprocess.run([rtlsim, "--image", image, "--board", BOARD, "--print-flows", "--quiet"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True).stdout
    return [(int(t), int(p), [x.split("=") for x in m.split(",") if "=" in x and not x.startswith("idle_timeout")], re.findall(r"[^,(]+(?:\([^()]*\))?", a))
            for t, p, m, a in re.findall(r"^table=(\d+),priority=(\d+)(.*) actions=(.*)$", out, re.M)]


def follow(flows, port, dst, vid=None, src="02:00:00:00:00:01", **fields):
    """Who gets a frame that came in on a port: [(who, VID)], the VID None without a tag. "cpu" is the CPU, "learn" the
    chip's own copy, by which it learns the source. It isn't an IP one, but for what fields have: dl_type="0x0800"."""
    meta, got = 0, []

    def matches(field, want):
        value, _, mask = want.partition("/")
        if field == "vlan_vid":
            return (0 if vid is None else 0x1000 | vid) & int(mask or "0x1fff", 0) == int(value, 0)
        if field == "metadata":
            return meta & int(mask, 0) == int(value, 0)
        return {"in_port": str(port + 1), "dl_dst": dst, "dl_src": src, **fields}.get(field) == want

    def go(table):
        """What the tables do with the frame, from this one on"""
        nonlocal meta, vid
        while table is not None:
            hit = max((f for f in flows if f[0] == table and all(matches(*m) for m in f[2])), key=lambda f: f[1], default=(0, 0, [], []))
            for a in hit[3]:
                kind, _, arg = a.partition(":")
                if kind == "CONTROLLER":
                    got.append(("learn" if table == 1 else "cpu", vid))
                elif kind == "output" and int(arg) != port + 1:
                    got.append((int(arg) - 1, vid))
                elif a.startswith("resubmit(,"):
                    go(int(a[10:-1]))
                elif kind == "load":
                    meta |= 1 << int(re.fullmatch(r"0x1->OXM_OF_METADATA\[(\d+)\]", arg)[1])
                elif kind in ("push_vlan", "pop_vlan"):
                    vid = 0 if kind == "push_vlan" else None
                elif kind == "set_field":
                    vid = int(arg.split("->")[0]) & 0xfff
                elif kind == "write_metadata":
                    value, mask = (int(x, 0) for x in arg.split("/"))
                    meta = meta & ~mask | value
            table = next((int(a[11:]) for a in hit[3] if a.startswith("goto_table:")), None)
    go(0)
    return got
