#!/usr/bin/env python3
"""test_mirror.py - port mirroring (src/sys/mirror.h), without a firmware.

    tests/mirror/test_mirror.py [--rtlsim build/rtlsim]

Port M gets a copy of what other ports receive or send. The test sets the
registers as a firmware does and follows frames through the flows that rtlsim
makes of them (tests/flows.py):

- CHIP, TAGGED and GROUP have what an RTL8372 did with 207 frames between three
  of its ports, and rtlsim has to do the same;
- the same for 96 more, all the ways to have a frame come in on one of its ports
  3 to 6, two others send it on, one with a tag and one without, and the fourth
  be the mirror port: the copy looks as the lower of the copied ports sends it;
- so for what a test of the chip didn't ask, but its rule says: more than two
  copied ports, some without a link; a frame that a port may not take, one that
  is trapped, a snooped multicast group;
- a trunk group's frame is copied if OVS takes the copied port for it, and
  nothing is copied that a port without a link would have sent, be it that only
  rtlsim knows of that;
- a copy passes the limits of the port it came in on and of the mirror port, and
  before that one a meter for copies alone, which lets less through at once;
- a mirror that has nothing to copy, or nowhere to, changes no flow.

With --ofp, and the test standing in for Open vSwitch (tests/ofp), one write to
either register changes the flows. And the frames that rtlsim switches by itself
are copied too: the CPU's own, and other switches' loop probes.
"""
import argparse, itertools, os, struct, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, ".."), os.path.join(HERE, "../ofp")]
from flows import BOARD, CPU, LOOP, SWITCH, compiled, sfrs, walk, write_image
from rtlsim_ctl import Sim
from test_ofp import FLOW_MOD, PACKET_IN, connect

A, B, M, R = 3, 4, 5, 6		# physical. B is the port that is copied, M the mirror port
NAME = {A: "A", B: "B", M: "M", R: "R", CPU: "switch"}
CTRL, CONF, ISOLATION, STATES, TRUNK, LOOKUP = 0x6048, 0x604c, 0x50c0, 0x5310, 0x4f38, 0x5350
ACCEPT, VLAN_CTRL, FILTER, LACP, TRAP_TO, RLDP = 0x4e10, 0x4e14, 0x4e18, 0x4ed4, 0x6724, 0x106c
PASS, LIMIT_IN, LIMIT_OUT, LIMITED, FORCE = 0x4c10, 0x4c18, 0x1c34, 1 << 20 | 64, 0x6344
DISABLED, BLOCKING, LEARNING = range(3)
NINE_PORTS = os.path.join(HERE, "../../boards/keeplink_kp_9000_9xhpml_v1_2.json")
MAC = {"A": "02:00:00:00:00:0a", "B": "02:00:00:00:00:0b", "R": "02:00:00:00:00:0d", "switch": "02:00:00:00:00:0e", "nobody": "02:00:00:00:00:99",
       "all": "ff:ff:ff:ff:ff:ff", "LACP": "01:80:c2:00:00:02", "239.1.2.3": "01:00:5e:01:02:03"}
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def mirror(received=(), sent=(), port=M, on=1):
    return [(CTRL, port << 1 | on), (CONF, sum(1 << p for p in received) << 16 | sum(1 << p for p in sent))]


def state(port, how):
    return STATES, 0xfffff & ~(3 << 2 * port) | how << 2 * port


def vlan(vid, untagged=(), tagged=()):
    """A VLAN's entry. The CPU is in it"""
    return [(0x5cb8, 1 << 25 | sum(1 << p for p in untagged) << 10 | sum(1 << p for p in (*untagged, *tagged, CPU))), (0x5cac, vid << 16 | 3 << 8 | 3)]


def host(name, port, vid=1):
    """The L2 table's entry for its address"""
    mac = int(MAC[name].replace(":", ""), 16)
    return [(0x5cb8, mac & 0xffffffff), (0x5cbc, (port & 3) << 30 | 1 << 29 | vid << 16 | mac >> 32), (0x5cc0, 7 << 2 | port >> 2), (0x5cac, 4 << 8 | 3)]


BASE = [*SWITCH.items(), *vlan(1, (A, B, M)), *host("A", A), *host("B", B), *host("switch", CPU)]
ALL_OF_B = mirror([B], [B])
SETUPS = [("no mirror", []), ("what B receives", mirror([B])), ("what B sends", mirror([], [B])), ("all that A and B do", mirror([A, B], [A, B])),
          ("all that B does, which may not send to M", [*ALL_OF_B, (ISOLATION + 4 * B, 0x3f8 & ~(1 << M))]), ("the same, M learning", [*ALL_OF_B, state(M, LEARNING)]),
          ("the same, B blocked", [*ALL_OF_B, state(B, BLOCKING)]), ("the same, M blocked", [*ALL_OF_B, state(M, BLOCKING)]), ("the same, M disabled", [*ALL_OF_B, state(M, DISABLED)])]
# a frame: the port it comes in on, the address it is for, and its tag; and for each of the set-ups, where it goes, and with which tag
CHIP = """
B A      -    A    A,M     A    A,M     A    A  M     A  A
B all    -    A,M  A,M     A,M  A,M     A    A  M     A  A
B nobody -    A,M  A,M     A,M  A,M     A    A  M     A  A
B B      -    -    M       -    M       -    -  M     -  -
B A      1    A    A,M:1   A    A,M     A    A  M:1   A  A
B A      99   -    M:99    -    M:99    -    -  M:99  -  -
B LACP   -    -    M       -    M       -    -  M     -  -
B switch -    -    M       -    M       -    -  M     -  -
A B      -    B    B       B,M  B,M     B,M  B  -     B  B
A all    -    B,M  B,M     B,M  B,M     B,M  B  M     B  B
A B      1    B    B       B,M  B,M     B,M  B  -     B  B
M A      -    A    A       A    A       A    -  A     -  -
M all    -    A,B  A,B     A,B  A,B     A,B  -  A     -  -
B all    1    A,M  A,M     A,M  A,M     A    A  M:1   A  A
A all    1    B,M  B,M     B,M  B,M     B,M  B  M     B  B"""
# the same for VLAN 10, which has A with a tag. All that B does is copied
TAGGED_SETUPS = [("B with a tag, and M not at all", vlan(10, tagged=(A, B))), ("B with a tag, M without", vlan(10, (M,), (A, B))), ("B without a tag, M with one", vlan(10, (B,), (A, M)))]
TAGGED = """
B A      10   A:10,M:10  A:10,M:10  A:10,M:10
A B      10   B:10,M:10  B:10,M:10  B,M
B all    10   A:10,M:10  A:10,M     A:10,M:10
A all    10   B:10,M:10  B:10,M     B,M:10"""
# and with B and M a trunk group, of which the chip took B for these frames
GROUP_SETUPS = [("no mirror", []), ("what B receives", mirror([B])), ("what M receives, copied to B", mirror([M], port=B)), ("what A receives", mirror([A]))]
GROUP = """
B A      -    A    A,M    A    A
B all    -    A    A,M    A    A
B nobody -    A    A,M    A    A
B B      -    -    M      -    -
B A      1    A    A,M:1  A    A
B A      99   -    M:99   -    -
B LACP   -    -    M      -    -
B switch -    -    M      -    -
A B      -    B    B      B    B,M
A all    -    B    B      B    B,M
A B      1    B    B      B    B,M:1
M A      -    A    A      A,B  A
M all    -    A    A      A,B  A
B all    1    A    A,M:1  A    A
A all    1    B    B      B    B,M:1"""


def goes(flows, port, to, vid=None, cpu=False, **frame):
    """Where a frame goes, as the tables above have it. cpu: with the CPU"""
    names = {**NAME, **({"cpu": "switch"} if cpu else {})}
    return ",".join(sorted(names[who] + ("" if tag is None else f":{tag}") for who, tag, _ in walk(flows, port, MAC[to], vid, **frame) if who in names)) or "-"


def as_the_chip(switch, name, setups, table, *more, **how):
    rows = [r.split() for r in table.strip().split("\n")]
    for i, (setup, regs) in enumerate(setups):
        flows = switch(*more, *regs)
        wrong = [f"{port} to {to}, tag {tag}: {got}, not {want[i]}" for port, to, tag, *want in rows
                 if (got := goes(flows, next(p for p in NAME if NAME[p] == port), to, None if tag == "-" else int(tag), **how)) != want[i]]
        check(not wrong, f"{name}{setup}: {len(rows)} frames go where the chip has them {wrong or ''}")


def one_with_a_tag(plain, tagged, port, vid, copied, down=None):
    """What gets to two ports, one without a tag and one with it, and to a mirror port: as the lowest of the copied ones with a link sends it"""
    looks = {p: vid if p == tagged else None for p in sorted((plain, tagged)) if p != down}
    return {NAME[p]: t for p, t in looks.items()} | {NAME[port]: t for p, t in reversed(looks.items()) if p in copied}


def the_lowest(switch):
    """A broadcast that more than one copied port sends on"""
    wrong = []
    for frm, port, plain, tagged in itertools.permutations((A, B, M, R)):
        for sent in [], [plain], [tagged], [plain, tagged]:
            flows = switch(*vlan(10, (plain,), (frm, tagged)), *mirror([], sent, port))
            got = {NAME[who]: tag for who, tag, _ in walk(flows, frm, MAC["all"], 10) if who in NAME and who != CPU}
            if got != one_with_a_tag(plain, tagged, port, 10, sent):
                wrong.append(f"from {frm}, {plain} without a tag and {tagged} with one, to {port} a copy of what {sent} send: {got}")
    check(not wrong, f"two ports send a frame on, one with a tag and one without: the copy looks as the lower of the copied ones sends it, in all 96 ways {wrong[:3] or ''}")
    wrong = []
    for n in range(128):		# a switch with ports 0 to 8. Those below 7 send on what comes in on 8, and which of them have a tag?
        tagged = [p for p in range(7) if n >> p & 1]
        flows = switch(*((ISOLATION + 4 * p, 0x3ff) for p in range(9)), *vlan(10, set(range(7)) - set(tagged), (8, *tagged)), *mirror([], range(7), 7), board=NINE_PORTS)
        for low in range(8):		# the lowest one with a link
            got = {who: tag for who, tag, _ in walk(flows, 8, MAC["all"], 10, down=range(low)) if who in range(9)}
            looks = {p: 10 if p in tagged else None for p in range(low, 7)}
            if got != looks | ({7: looks[low]} if looks else {}):
                wrong.append(f"{tagged} with a tag, none below {low} with a link: {got}")
    check(not wrong, f"seven do, each with a tag or without, and the first ones without a link: as the lowest that has one, in all 1,024 ways {wrong[:3] or ''}")


def by_the_rule(switch):
    """What the chip wasn't asked"""
    both = switch(*ALL_OF_B)
    got = goes(both, B, "A", 1, down=[M]), goes(both, A, "B", down=[B]), goes(switch(*vlan(1, (A, B)), *ALL_OF_B), A, "all", down=[B])
    check(got == ("A,M:1", "-", "-"), f"to a port without a link: nothing goes out there, so there is nothing to copy {got[1:]}")
    got = [goes(switch(*ALL_OF_B, (FORCE + 4 * B, 0x195)), A, to) for to in ("B", "all")]		# its MAC's link
    check(got == ["-", "M"], f"B down at its own end alone, which Open vSwitch has as up: a frame to it isn't copied, and M gets a broadcast once {got}")
    apart = vlan(1, (A, B))
    got = [goes(switch(*apart, *mirror([], [B])), p, "all") for p in (A, B)]
    check(got == ["B,M", "A"], f"what B sends, and M isn't in the VLAN: a broadcast from A, but not B's own {got}")
    for what, regs, vid in (("without a tag, where B takes tagged ones only", [(ACCEPT, 1 << 2 * B)], None), ("in a VLAN that B isn't in, and filters", [*vlan(7, (A,)), (VLAN_CTRL, 4), (FILTER, 0x3ff)], 7)):
        off, on = (goes(switch(*regs, *m), B, "all", vid, cpu=True) for m in ([], ALL_OF_B))
        check((off, on) == ("-", "M" + (f":{vid}" if vid else "")), f"a frame {what}: dropped, and copied as it came in {off} {on}")
    got = goes(switch((LACP, 0x10), (TRAP_TO, 9), *ALL_OF_B), B, "LACP", cpu=True)
    check(got == "M,switch", f"one that is trapped: to the CPU, and copied {got}")
    got = [goes(switch((RLDP, on), *ALL_OF_B), B, "all", cpu=True, dl_type="0x8899") for on in (0, 1)]
    check(got == ["A,M,switch:1", "switch"], f"a loop probe goes as any broadcast, and with loop detection on to that alone, which copies it {got}")
    group = [(0x5cb8, 0), (0x5cbc, (1 << B & 3) << 30 | 0x1f010203), (0x5cc0, 1 << B >> 2), (0x5cac, 4 << 8 | 3), (LOOKUP, 8)]
    got = [goes(switch(*group, *mirror([], [p])), A, "239.1.2.3", ip="239.1.2.3") for p in (B, R)]
    check(got == ["B,M", "B"], f"a snooped multicast group's: copied where B sends them {got}")


def in_a_group(switch):
    """Ports B and R are a trunk group, or M and R"""
    group = [(TRUNK, 1 << B | 1 << R), *vlan(1, (A, B, R), (M,))]
    flows = switch(*group, *mirror([], [B]))
    got = [goes(flows, A, "B", pick=p) for p in (B, R)], [goes(flows, A, "all", pick=p) for p in (B, R)]
    check(got == (["B,M", "R"], ["B,M:1", "M:1,R"]), f"B and port {R} are a group, and what B sends is copied: what goes out of port {R} isn't {got}")
    got = [goes(switch(*group, *mirror([B], [B])), p, "A") for p in (B, R)]
    check(got == ["A,M", "A"], f"... nor what comes in there {got}")
    as_the_chip(switch, "B and M are one, ", GROUP_SETUPS, GROUP, (TRUNK, 1 << B | 1 << M), pick=B)
    flows = switch((TRUNK, 1 << B | 1 << M), *mirror([A]))
    got = goes(flows, A, "B", pick=M), goes(flows, A, "all", pick=M)
    check(got == ("M", "M"), f"... and of what goes out of M there is no copy {got}")
    flows = switch((TRUNK, 1 << M | 1 << R), *vlan(1, (), (A, B)), *mirror([], [A]))
    got = goes(flows, B, "A"), goes(flows, R, "A"), goes(flows, M, "A")
    check(got == ("A:1,M:1", "A:1,M:1", "A:1"), f"M and port {R} are one: M gets what comes in on that and A sends, but not what comes in on itself {got}")
    got = goes(switch((TRUNK, 1 << M | 1 << R), *mirror([R]), (ISOLATION + 4 * R, 0x3f8 & ~(1 << M))), R, "A")
    check(got == "A", f"... nor, if port {R} may not send to it, what comes in there {got}")


def with_limits(switch):
    limits = [(PASS, 0), (LIMIT_IN + 4 * B, LIMITED), *((LIMIT_OUT + 0x400 * p, LIMITED) for p in (A, B, M))]
    flows = switch(*limits, *mirror([B], [B]))
    got = [{NAME[who]: m for who, _, m in walk(flows, p, MAC[to]) if who in NAME} for p, to in ((B, "A"), (A, "B"), (B, "all"))]
    IN, OUT_A, OUT_B, COPIES, OUT_M = 101 + B, 201 + A, 201 + B, 301 + M, 201 + M
    check(got == [{"A": [IN, OUT_A], "M": [IN, COPIES, OUT_M]}, {"B": [OUT_B], "M": [COPIES, OUT_M]}, {"A": [IN, OUT_A], "M": [IN, OUT_M]}],
          f"a copy passes the limits of the port that the frame came in on and of M, and before M's the one for copies, which a broadcast that M gets anyway doesn't {got}")

    def meters(*regs):
        """{meter: rate and burst} for these registers"""
        found = {}
        switch(*regs, meters=found)
        return {int(k): v.split("rate=")[1].replace("burst_size=", "") for k, v in found.items()}
    ten = LIMIT_OUT + 0x400 * M, 1 << 20 | 640		# 10 Mbit/s
    got = [meters(ten, *mirror([B])), meters(ten, *mirror([], [B])), meters(ten, *mirror([B]), (0x4c8c, 1 << M)), meters(ten), meters(*mirror([B]))]	# 4c8c: flow control for what comes in
    both = {201 + M: "10240 2560", 301 + M: "10240 525"}
    check(got == [both, both, both, {201 + M: "10240 2560"}, {}], f"M may send 10 Mbit/s: 64 KB of copies get through at once, as on a switch, and more of the frames that would wait there. No mirror or no limit, no such meter {got}")


def nothing_to_copy(switch):
    plain = switch()
    for what, regs in (("that is off", mirror([B], [B], on=0)), ("of no port", mirror()), ("of M's own frames", mirror([M], [M])), ("of the CPU's port", mirror([CPU], [CPU])),
                       ("to the CPU's port", mirror([B], [B], CPU)), ("to port 15, which there isn't", mirror([B], [B], 15))):
        check(switch(*regs) == plain, f"a mirror {what}: no flow is other than without")
    for how in (DISABLED, BLOCKING, LEARNING):
        check(switch(state(M, how), *ALL_OF_B) == switch(state(M, how)), f"... nor is one while M is {('disabled', 'blocking', 'learning')[how]}")
    more = [f for f in switch(*ALL_OF_B) if f not in plain and (f[0], f[1]) not in ((0, 300), (8, 1), (9, 1))]
    other = {(t, dict(match).get("in_port")) if t == 0 else (t, None) for t, _, match, _ in more}
    check(other == {(0, str(B + 1)), (2, None), (3, None)}, f"with one, there are flows of its own, and others for what comes in on B or goes out of B or M {other}")


def on_the_wire(rtlsim, d):
    """The flows as the switch gets them, while a firmware changes one register after the other, here at each character on its UART"""
    first = [*BASE, *mirror([], [], port=R)]
    steps = [("a copied port: a flow for its frames, and one for the copy", (CONF, 1 << 16 + B), [B], R), ("another one", (CONF, 1 << 16 + A), [A], R),
             ("what that one sends: a flow for each port but the two", (CONF, 1 << A), [B, M, 7, 8], R), ("another mirror port", (CTRL, M << 1 | 1), [B, R, 7, 8], M), ("off", (CTRL, M << 1), [], None)]
    image, path = os.path.join(d, "steps.bin"), os.path.join(d, "ofp.sock")
    write_image(image, [], bytes((0x75, 0x98, 0x50)) + b"".join(	# mov SCON,#0x50: the UART receives
        b"".join(bytes((0x75, s, v)) for r in regs for s, v in sfrs(*r)) + bytes.fromhex("3098fd c298")	# jnb RI,.; clr RI
        for regs in [first, *([s[1]] for s in steps), [*ALL_OF_B, (RLDP, 1)], [(RLDP, 0)]]) + LOOP)
    p = subprocess.Popen([rtlsim, "--image", image, "--board", BOARD, "--ofp", path, "--cycles", "0", "--quiet"], stdin=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0)
    IN_PORT = bytes.fromhex("80000004")		# its OXM header, before the port
    # as Open vSwitch has them: load:0x1->OXM_OF_METADATA[bit], move:<a tag>-><register 1> or back, resubmit(,table)
    mark = lambda bit: f"ffff 0018 00002320 0007 {bit << 6:04x} 80000408 0000000000000001"
    move = lambda a, b: f"ffff 0018 00002320 0006 0010 0000 0000 {a} {b}"
    look = lambda table: f"ffff 0010 00002320 000e fff8 {table:02x} 000000"
    TAG, REG1 = "00000802", "00010204"

    def apply(*actions):
        b = bytes.fromhex(" ".join(actions))
        return b"\0\x04" + (8 + len(b)).to_bytes(2, "big") + bytes(4) + b
    try:
        sw = connect(path)

        def comes(ports, to, received):
            """Within 5 s, the switch has flows for the frames of these ports, and one that sends the copies to a port"""
            first = apply(mark(39), *([mark(37), move(TAG, REG1)] if received else []), look(0), look(9))
            want = {p + 1: first for p in ports}, [] if to is None else [apply(move(REG1, TAG), f"0000 0010 {to + 1:08x} ffff 000000000000")]
            end = time.monotonic() + 5
            while time.monotonic() < end:
                sw.sync()
                got = ({int.from_bytes(f[2][f[2].index(IN_PORT) + 4:][:4], "big"): sw.acts[f] for f in sw.flows if f[:2] == (0, 300)}, [sw.acts[f] for f in sw.flows if f[0] == 9])
                if got == want:
                    return not sw.refused
            return False
        check(comes([], None, 0) and sw.flows, f"on the wire: a mirror without a port to copy: none of the {len(sw.flows)} flows is for it")
        for name, _, ports, to in steps:
            sw.got.clear()
            p.stdin.write(b"x")
            check(comes(ports, to, len(ports) == 1) and {k for k, _ in sw.got} == {FLOW_MOD}, f"... {name}, after one write to a register")
        sw.send(12, struct.pack("!B7xI60x", 2, M + 1))		# a PORT_STATUS: M has a link
        got, probe = [], bytes.fromhex(MAC["LACP"].replace(":", "") + "00e04c000000 8899 23").ljust(60, b"\0")
        for on in True, False:
            p.stdin.write(b"x")
            end = time.monotonic() + 5
            while any(f[:2] == (0, 400) for f in sw.flows) != on and time.monotonic() < end:		# loop detection's own flow
                sw.sync()
            sw.out.clear()
            sw.send(PACKET_IN, struct.pack("!IHBBQHH4sI6x", 0xffffffff, len(probe), 0, 0, 0, 1, 12, IN_PORT, B + 1) + probe)
            sw.sync()
            got.append(sw.out[:])
        check(got == [[(M + 1, probe)], []], f"a loop probe to an address that is trapped comes up: loop detection sends it on, but only while it is on {[[p for p, _ in g] for g in got]}")
    finally:
        p.kill()
        p.wait()


def by_itself(rtlsim, d):
    """The frames that rtlsim switches, not Open vSwitch"""
    image = os.path.join(d, "loop.bin")
    write_image(image, {}, LOOP)
    with Sim(image, board=BOARD, rtlsim=rtlsim, args=["--quiet"]) as sim:
        def regs(*writes):
            for r in writes:
                for s, v in sfrs(*r):
                    sim.poke(f"s:{s:#x}", [v])

        def left():
            """{port: its frame's tag, or None}. A port with two frames has a list"""
            got = {}
            for _, p, f in sim.nic_read():
                got.setdefault(NAME[p], []).append(int.from_bytes(f[14:16], "big") if f[12:14] == b"\x81\x00" else None)
            return {p: t[0] if len(t) == 1 else t for p, t in got.items()}

        def cpu_sends(to="all", ports=None, vid=None, keep=False):
            """A frame of the CPU's: switched, or for the ports that the CPU tag behind its MACs names"""
            f = bytes.fromhex(MAC[to].replace(":", "")) + b"\x02\0\0\0\0\x0e"
            if ports:
                f += b"\x88\x99\x04\0" + (0x80 * keep).to_bytes(2, "big") + sum(1 << p for p in ports).to_bytes(2, "big")
            f = (f + (b"" if vid is None else b"\x81\x00" + vid.to_bytes(2, "big")) + b"\x88\xb5").ljust(72, b"\0")
            for s, v in zip((0xa2, 0xa3, 0xa0), (0x78, 0x90, 1)):		# CPU_TX_CURR_PKT
                sim.poke(f"s:{s:#x}", [v])
            at = 0x8000 | int.from_bytes(sim.peek("s:0xa6", 1) + sim.peek("s:0xa7", 1), "big") * 8
            sim.poke("x:0x100", bytes((0, 0, 0, 0, len(f), 0, 0, 0)) + f)
            for s, v in zip(range(0xb3, 0xb8), (0x00, 0x01, at & 0xff, at >> 8, 10)):
                sim.poke(f"s:{s:#x}", [v])
            regs((0x7850, 1))		# NIC_TXCMD
            return left()

        def neighbour(port, own=None, size=60):
            """A loop probe comes in: another switch's, or this one's own"""
            sim.nic_inject(port, own or (b"\xff" * 6 + b"\x00\xe0\x4c\0\0\0" + b"\x88\x99\x23" + b"\x01\x02\x03\x04\x05\x06").ljust(size, b"\0"))
            return left()

        def as_the_lower(send, members):
            """Two copied ports send a frame, one with a tag and one without, in all 24 ways to choose the ports: is the copy as the lower
            one sends it, and as the other does when that has no link? Says which weren't"""
            wrong = []
            for frm, port, plain, tagged in itertools.permutations((A, B, M, R)):
                regs(*vlan(7, members(frm, plain), (tagged,)), *mirror([], [plain, tagged], port))
                for down in None, min(plain, tagged):
                    if down:
                        sim.link(down, False)
                    got = send(frm)
                    if down:
                        sim.link(down)
                    if got != one_with_a_tag(plain, tagged, port, 7, [plain, tagged], down):
                        wrong.append(f"{plain} without a tag and {tagged} with one, {f'{down} without a link, ' if down else ''}to {port}: {got}")
            return wrong[:3] or ''
        for p in (A, B, M):
            sim.link(p)
        regs(*BASE, *host("B", B, 7), (0x7844, 0x7fd), (0x7860, 1), state(M, 3))		# the CPU port's TX area, and sending on; all ports forward
        sim.nic_capture()
        got = cpu_sends(), cpu_sends("B")
        check(got == ({"A": None, "B": None, "M": None}, {"B": None}), f"the CPU's own frames, without a mirror {got}")
        regs(*ALL_OF_B)
        got = cpu_sends(), cpu_sends("B"), cpu_sends("A"), cpu_sends(ports=[B]), cpu_sends(ports=[A])
        check(got == ({"A": None, "B": None, "M": None}, {"B": None, "M": None}, {"A": None}, {"B": None, "M": None}, {"A": None}),
              f"what B sends is copied: a broadcast that M gets anyway, once; one to B, or for B alone, to M as well {got}")
        regs(*vlan(7, tagged=(A, B)))
        got = cpu_sends("B", vid=7), cpu_sends(vid=7), cpu_sends(ports=[A], vid=7)
        check(got == ({"B": 7, "M": 7}, {"A": 7, "B": 7, "M": 7}, {"A": 7}), f"in a VLAN that B has with a tag, and M not at all: as B sends it {got}")
        regs(*vlan(7, (B, ), (A, M)))
        got = cpu_sends("B", vid=7), cpu_sends(vid=7), cpu_sends(ports=[B], vid=7, keep=True)
        check(got == ({"B": None, "M": None}, {"A": 7, "B": None, "M": 7}, {"B": 7, "M": 7}), f"B without a tag, and M with one: as B sends it, unless M gets it anyway {got}")
        sim.link(R)
        wrong = as_the_lower(lambda frm: cpu_sends(vid=7), lambda frm, plain: (plain,))
        check(not wrong, f"one that two copied ports send, one with a tag and one without: as the lower sends it, or the other if that has no link, in all 24 ways {wrong}")
        sim.link(R, False)
        regs(*vlan(7, (B, ), (A, )), *host("B", B))		# it may have been forgotten with the link
        regs(*mirror([B]))
        got = cpu_sends("B")
        check(got == {"B": None}, f"what B receives is copied: not what the CPU sends there {got}")
        regs(*ALL_OF_B, state(M, BLOCKING))
        got = cpu_sends("B")
        regs(state(M, 3))
        sim.link(M, False)
        got = got, cpu_sends("B")
        sim.link(M)
        sim.link(B, False)
        got = *got, cpu_sends(ports=[B])
        sim.link(B)
        check(got == ({"B": None}, {"B": None}, {}), f"M blocked, or without a link: only to B; for B alone, which has no link: nowhere {got}")
        regs(*vlan(7, (A, B)), *host("B", B), state(B, BLOCKING))		# forgotten with the link
        got = cpu_sends(vid=7), cpu_sends("B"), cpu_sends(ports=[B])
        regs(state(B, 3))
        check(got == ({"A": None}, {}, {"B": None, "M": None}), f"B blocked: a broadcast and one to B don't leave there, so M gets no copy; one for B alone does {got}")

        # loop probes
        regs((RLDP, 0x01), *vlan(1, (A, B)), *vlan(7, (A,), (B,)))
        got = neighbour(A), neighbour(B)
        check(got == ({"B": None, "M": None}, {"A": None, "M": None}), f"another switch's loop probe, that B sends on, or receives: copied {got}")
        got = [neighbour(B, size=59)]
        sim.link(M, False)
        got.append(neighbour(B))
        sim.link(M)
        check(got == [{"M": None}, {"A": None}], f"one that is cut short: kept, and copied; and M without a link: not copied {got}")
        regs(*((0x4e1c + 4 * i, 0x007007) for i in range(5)))		# every port's untagged frames are VLAN 7's
        got = neighbour(A), neighbour(B)
        check(got == ({"B": 7, "M": 7}, {"A": None, "M": None}), f"in a VLAN that B has with a tag: as B sends it, and as it came in there {got}")
        regs(*mirror([], [A]))
        got = neighbour(A), neighbour(B)
        check(got == ({"B": 7}, {"A": None, "M": None}), f"what A sends is copied: the one that came in there isn't {got}")
        sim.link(R)
        wrong = as_the_lower(neighbour, lambda frm, plain: (frm, plain))
        check(not wrong, f"two copied ports send it on, one with a tag and one without: as the lower sends it, or the other if that has no link, in all 24 ways {wrong}")
        regs((TRUNK, 1 << M | 1 << R), *vlan(7, (A, B, M, R)), *mirror([R]))
        got = neighbour(R), neighbour(M)
        regs((TRUNK, 0))
        sim.link(R, False)
        check(got == ({"A": None, "B": None, "M": None}, {"A": None, "B": None}), f"M and port {R} are a group: M gets a copy of what comes in on that, not on itself {got}")
        regs((0x5cb8, 1 << A | 1 << B), (0x5cac, 7 << 16 | 3 << 8 | 3), *ALL_OF_B)		# without the bit that has it valid
        got = neighbour(A), neighbour(B)
        regs(*vlan(7, (A,), (B,)))
        check(got == ({}, {"M": None}), f"in a VLAN that there isn't: it goes nowhere, and is copied where it came in {got}")
        regs(*ALL_OF_B, state(B, BLOCKING))
        got = neighbour(A), neighbour(B)
        check(got == ({}, {"M": None}), f"B is blocked: what comes in there is copied, and goes nowhere else {got}")
        regs(state(B, 3), (0x1078, 1 << B), (RLDP, 0x21))		# from B, and by itself
        sim.run(10)
        mine = [(NAME[p], f) for _, p, f in sim.nic_read()]
        check([p for p, _ in mine] == ["B"], f"the switch's own probe leaves by B alone {[p for p, _ in mine]}")
        got = neighbour(B, mine[0][1]), neighbour(A, mine[0][1])
        check(got == ({"M": None}, {}), f"it comes back, there or on A: kept, and copied if it was on B {got}")
        regs((CTRL, 0))
        got = neighbour(B), neighbour(B, mine[0][1])
        check(got == ({"A": None}, {}), f"with the mirror off, nothing is {got}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-mirror-") as d:
        def switch(*regs, board=BOARD, meters=None):
            return compiled(a.rtlsim, os.path.join(d, "regs.bin"), [*BASE, *regs], meters, board)
        as_the_chip(switch, "", SETUPS, CHIP)
        as_the_chip(switch, "VLAN 10, ", TAGGED_SETUPS, TAGGED, *host("A", A, 10), *host("B", B, 10), *ALL_OF_B)
        for test in (the_lowest, by_the_rule, in_a_group, with_limits, nothing_to_copy):
            test(switch)
        on_the_wire(a.rtlsim, d)
        by_itself(a.rtlsim, d)
    print("test_mirror: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
