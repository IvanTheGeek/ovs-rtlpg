"""flows.py - a switch set up through its registers alone, and where rtlsim's flows take a frame.

For tests without a firmware. write_image() makes an image that writes registers
as a firmware does; compiled() is what rtlsim compiles them to (--print-flows),
follow() takes a frame through that, and limits() says which meters it passes.
SWITCH is a plain switch: VLAN 1 on every port of BOARD, untagged, each may send
to every other and the CPU.
"""
import ipaddress, os, re, subprocess

BOARD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../boards/hasivo_s600w_4gt_2xgt_se.json")		# all copper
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


def compiled(rtlsim, image, regs, meters=None, board=BOARD, args=()):
    """The flows for these registers: [(table, priority, match fields, actions)]. Puts the meters into a dict, if given one."""
    write_image(image, regs, HALT)
    out = subprocess.run([rtlsim, "--image", image, "--board", board, "--print-flows", "--quiet", *args],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True).stdout
    if meters is not None:
        meters.update(re.findall(r"^meter=(\d+) (.*)$", out, re.M))
    return [(int(t), int(p), [x.split("=") for x in m.split(",") if "=" in x and not x.startswith("idle_timeout")],
             re.findall(r"[^,(]+(?:\((?:[^()]|\([^()]*\))*\))?", a))
            for t, p, m, a in re.findall(r"^table=(\d+),priority=(\d+)(.*) actions=(.*)$", out, re.M)]


def follow(flows, port, dst, vid=None, **frame):
    """Who gets a frame that came in on a port: [(who, VID)], the VID None without a tag. who: a port, ports of which it
    is one, "cpu", or "learn", the chip's own copy, by which it learns the source. The frame: walk()"""
    return [(who, tag) for who, tag, _ in walk(flows, port, dst, vid, **frame)]


def limits(flows, port, dst, vid=None, **frame):
    """{who: the meters that the frame passes on its way there}"""
    return {who: passed for who, _, passed in walk(flows, port, dst, vid, **frame)}


def walk(flows, port, dst, vid=None, src="02:00:00:00:00:01", ip=None, pick=None, down=(), **fields):
    """follow() and limits() in one: [(who, VID, meters)]. The frame is a UDP one to an IP address, or not an IP one;
    fields: what else there is to match, as the flows have it, or instead: dl_type="0x0806", arp_op="1". pick: the port that
    Open vSwitch takes of a group, or it is the group that gets the frame; down: the ports without a link, which it never takes."""
    meta, kept, got, passed = 0, None, [], []		# kept: the tag in register 1
    fields = {"dl_src": src, **({"dl_type": "0x0800", "nw_proto": "17"} if ip else {}), **fields}

    def mac(text):
        return int(text.replace(":", ""), 16)

    def matches(field, want, in_port):
        value, _, mask = want.partition("/")
        if field == "in_port":
            return in_port == int(want)
        if field == "dl_dst":
            return mac(dst) & mac(mask or "ff:ff:ff:ff:ff:ff") == mac(value)
        if field == "vlan_vid":
            return (0 if vid is None else 0x1000 | vid) & int(mask or "0x1fff", 0) == int(value, 0)
        if field == "metadata":
            return meta & int(mask, 0) == int(value, 0)
        if field == "nw_dst":
            return ip is not None and ipaddress.ip_address(ip) in ipaddress.ip_network(want)
        return fields.get(field) == want

    def look(table, in_port=port + 1):
        """What a table has for the frame. Of two flows with the same priority Open vSwitch may take either, so they have to say the same"""
        hits = [f for f in flows if f[0] == table and all(matches(*m, in_port) for m in f[2])]
        best = [f[3] for f in hits if f[1] == max(h[1] for h in hits)] or [[]]
        assert all(a == best[0] for a in best), f"table {table} has {len(best)} flows of one priority for a frame: {best}"
        return best[0]

    def go(table):
        """What the tables do with the frame, from this one on"""
        nonlocal meta, kept, vid, passed
        while table is not None:
            hit = look(table)
            for a in hit:
                kind, _, arg = a.partition(":")
                if kind == "CONTROLLER":
                    got.append(("learn" if table == 1 else "cpu", vid, passed))
                elif kind == "output" and int(arg) != port + 1:
                    got.append((int(arg) - 1, vid, passed))
                elif limited := re.fullmatch(r"clone\(resubmit\((\d+),(\d+)\),output\(port=\1,max_len=65535\)\)", a):
                    to = int(limited[1])
                    if to != port + 1:
                        got.append((to - 1, vid, passed + [int(m[6:]) for m in look(int(limited[2]), to) if m.startswith("meter:")]))
                elif kind.startswith("bundle"):
                    group = tuple(int(p) - 1 for p in arg.rstrip(")").split(","))
                    up = [p for p in group if p not in down]
                    one = pick if pick in up else up[0] if up and len(group) == 1 else None
                    if up and (one is None or not kind.startswith("bundle_load")):
                        got.append((group if one is None else one, vid, passed))
                    if kind.startswith("bundle_load"):
                        meta = meta & ~0xffff0000 | (0xffff if one is None else one + 1) << 16
                elif a.startswith("resubmit(,"):
                    go(int(a[10:-1]))
                elif kind == "meter":
                    passed = passed + [int(arg)]
                elif kind == "load":
                    meta |= 1 << int(re.fullmatch(r"0x1->OXM_OF_METADATA\[(\d+)\]", arg)[1])
                elif a == "move:NXM_OF_VLAN_TCI[]->NXM_NX_REG1[0..15]":
                    kept = vid
                elif a == "move:NXM_NX_REG1[0..15]->NXM_OF_VLAN_TCI[]":
                    vid = kept
                elif kind in ("push_vlan", "pop_vlan"):
                    vid = 0 if kind == "push_vlan" else None
                elif kind == "set_field":
                    vid = int(arg.split("->")[0]) & 0xfff
                elif kind == "write_metadata":
                    value, mask = (int(x, 0) for x in arg.split("/"))
                    meta = meta & ~mask | value
            table = next((int(a[11:]) for a in hit if a.startswith("goto_table:")), None)
    go(0)
    return got
