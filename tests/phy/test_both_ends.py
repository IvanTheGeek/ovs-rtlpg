#!/usr/bin/env python3
"""test_both_ends.py - the two ends of a cable tell each other what they offer, --cable (src/net/cable.h), without a firmware.

    tests/phy/test_both_ends.py [--rtlsim build/rtlsim]

First the test is the cable's other end, and sends each message itself:
- a copper port takes any of the 256 offers there can be, and links at the best
  that it has in common with its own. The link goes and is back when the other
  end begins to negotiate, with the same offer, too, but not for an answer that
  is no news. Until the other end has said something, --link's speed holds;
- rtlsim answers, and says by itself what the port offers whenever its firmware
  has it begin: as it starts, with each speed and duplex, or switched off. A MAC
  whose link is forced down is no news for the other end, nor is a chip reset: the
  PHY goes on. But the setting is gone with the reset, and so the port offers all
  once it begins anew;
- an SFP cage's port offers the speed of its SerDes's mode, and nothing without
  a module, or after a chip reset. A copper module offers all up to its speed,
  whatever the SerDes does;
- with --ofp a port that has nothing in common with the other end stays up on the
  switch and passes nothing, as that end knows by itself. Before it has said
  something the port is taken down, as without this;
- an other end that isn't there, or doesn't read for long, holds nothing up, and
  has the right word in the end. What makes no sense is passed over.

Then two rtlsims are the two ends, with every pair of settings, and one that is
killed and starts again; and two ports of one. In the end, what an option can have
wrong.

The image does what it is sent the character of, and says when it has. rtlsim looks
at its sockets after it has taken a character and before it runs on. So what was
sent before a character has been heard when the next dot comes.
"""
import argparse, itertools, os, select, signal, socket, struct, subprocess, sys, tempfile
import test_sfp_link
from test_negotiation import ABILITIES, AN, CONTROL, LINKED, Bench, phy, port_speed
from test_one_end import DOWN, IDLE, force
from test_port_off import BOARD, CHANGED, HALT, HERE, OFF as PHY_OFF, ON as PHY_ON, P, PATIENCE, SPEEDS, SWITCH, UP, Ovs, code, power, reg_write
from test_sfp_link import LOOP, MODES, OFF, ONE, RESET, TEN, TWO_AND_A_HALF, USX, check, modes
from test_sfp_speed import GIG, module
sys.path.insert(0, os.path.join(HERE, "../../tools"))
import mksfp

BEGINS, ANSWER = 1, 2
LAST = 7					# the last port that has a PHY
HUNDRED = 0x05					# 100BASE-FX
ALL = 0x3f					# what a 2.5G PHY offers, of ABILITIES
OFFERS = {"auto": ALL, "10h": 0x01, "10f": 0x02, "10": 0x03, "100h": 0x04, "100f": 0x08, "100": 0x0c, "1000": 0x10, "2500": 0x20, "5000": 0}
PHYS = (31, 0xa434), (7, 0x13), (31, 0xa414), (7, 0x21)		# what Bench reads of a PHY


def reads(port):
    """The image's look at its switch: four registers, of which the last one is cleared, and that port's PHY, out of its UART"""
    out = b""
    for addr in (UP, SPEEDS, SPEEDS + 4, CHANGED):
        out += code(zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1))) + b"".join(bytes((0x85, sfr, 0x99)) for sfr in range(0xa4, 0xa8))	# mov SBUF,sfr
    for mmd, addr in PHYS:
        out += code(zip((0xc2, 0xc3, 0xc4, 0xa5, 0xa0), (addr >> 8, addr & 0xff, mmd << 3, port, 9))) + bytes((0x85, 0xa6, 0x99, 0x85, 0xa7, 0x99))
    return out + code(reg_write(CHANGED, 0x3ff))


DO = {"look": reads(P), "look at the last": reads(LAST), "nothing": b"", "off": code(power(PHY_OFF, P)), "on": code(power(PHY_ON, P)), "test": code(phy(P, CONTROL, 0x0940)),
      "tested": code(phy(P, CONTROL, 0x1340)), "anew": code(phy(P, AN, 0x3200)), "half a setting": code(port_speed(P, "100h", start=False)[7:]),
      "MAC down": code(reg_write(*force(P, DOWN))), "MAC free": code(reg_write(*force(P, IDLE))),
      "chip reset": code(reg_write(RESET, 1)) + LOOP,		# the image starts again, and says its first dot
      "cage's MAC down": code(reg_write(*force(ONE, DOWN))), "cage's MAC free": code(reg_write(*force(ONE, IDLE))),
      **{speed: code(port_speed(P, speed)) for speed in OFFERS},
      **{(one, two, rest): code(reg_write(MODES, modes(one, two, rest))) for one in (OFF, TEN, USX, GIG, TWO_AND_A_HALF, HUNDRED) for two, rest in ((OFF, 0), (TEN, 0), (OFF, 5))}}
NUMBER = {what: n for n, what in enumerate(DO)}


def write_image(path):
    """It says a dot, and then does what it is sent the number of, and says another, for ever"""
    dot, start = code([(0x99, ord("."))]), code([(0x98, 0x50)]) + b"".join(code(reg_write(*r)) for r in SWITCH.items())		# SBUF; SCON: the UART receives
    loop = len(start + dot)
    wait, back = bytes.fromhex("3098fd c298 e599"), b"\x02" + loop.to_bytes(2, "big")		# jnb RI,.; clr RI; mov A,SBUF; and ljmp loop
    at, table, bodies = loop + len(wait) + 6 * len(DO) + 3, b"", b""
    for n, do in enumerate(DO.values()):
        table += bytes((0xb4, n, 3, 2)) + (at + len(bodies)).to_bytes(2, "big")		# cjne A,#n, over the next; ljmp to what it does
        bodies += do + dot + back
    with open(path, "wb") as f:
        f.write(b"\x00\x40" + start + dot + wait + table + back + bodies)


class Look(Bench):
    """What the image has seen of its switch"""

    def __init__(self, seen, port=P):
        self.port = port
        self.regs = {a: int.from_bytes(seen[4 * i:4 * i + 4], "big") for i, a in enumerate((UP, SPEEDS, SPEEDS + 4, CHANGED))}
        self.phys = {r: int.from_bytes(seen[16 + 2 * i:18 + 2 * i], "big") for i, r in enumerate(PHYS)}
        self.reg, self.phy = self.regs.get, self.phys.get

    def speeds(self):
        """The ports with a link, and its speed"""
        up, speeds = self.regs[UP], self.regs[SPEEDS + 4] << 32 | self.regs[SPEEDS]
        return {p: LINKED[speeds >> 4 * p & 15] for p in range(10) if up >> (16 + p if p < 8 else p) & 1}

    def told(self, port=P):
        return bool(self.regs[CHANGED] >> port & 1)


class Rtlsim:
    """One that runs the image"""
    rtlsim = image = None

    def __init__(self, *args):
        self.p = subprocess.Popen([self.rtlsim, "--image", self.image, "--board", BOARD, "--cycles", "0", "--quiet", *args],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.read(1)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.p.kill()
        self.said = self.p.communicate()[1].decode()

    def read(self, n):
        got = b""
        while len(got) < n:
            more = select.select([self.p.stdout], [], [], PATIENCE)[0] and os.read(self.p.stdout.fileno(), n - len(got))
            if not more:
                raise RuntimeError(f"the image doesn't say that it is done: {got}")
            got += more
        assert got[-1:] == b".", got
        return got[:-1]

    def do(self, *what):
        for w in what:
            self.p.stdin.write(bytes((NUMBER[w],)))
            got = self.read(25 if w in ("look", "look at the last") else 1)
        return got

    def look(self, port=P):
        return Look(self.do("look" if port == P else "look at the last"), port)


class End:
    """The cable's other end: a socket, and the messages"""
    def __init__(self, path, to):
        self.socket, self.to = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM), to
        self.socket.bind(path)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        os.unlink(self.socket.getsockname())
        self.socket.close()

    def say(self, *message):
        self.socket.sendto(bytes(message), self.to)

    def heard(self):
        got = []
        while True:
            try:
                got.append(tuple(self.socket.recv(9, socket.MSG_DONTWAIT)))
            except BlockingIOError:
                return got


def best(offers):
    return ABILITIES[offers.bit_length() - 1] if offers else None


def listed(offers):
    return [a for i, a in enumerate(ABILITIES) if offers >> i & 1]


def copper(here, there):
    cable = "--cable", f"{P}={here},{there}", "--link", f"{P}=up"
    with End(there, here) as end, Rtlsim(*cable) as sim:
        sim.do("nothing")
        got, look = end.heard(), sim.look()
        check((got, look.link(), look.others()) == ([(BEGINS, ALL)], "1000f", listed(0x1f)),
              f"rtlsim starts: it says that the port begins, and with what. The other end has said nothing, so it has --link's {got} {look.link()}")
        got = []
        for message in (BEGINS, ALL), (BEGINS, ALL), (ANSWER, ALL), (ANSWER, 0x0f), (ANSWER, 0x0f), (BEGINS, 0), (ANSWER, 0), (ANSWER, ALL):
            end.say(*message)
            look = sim.look()
            got.append((look.link(), look.told(), end.heard()))
        answer = [(ANSWER, ALL)]
        check(got == [("2500f", True, answer), ("2500f", True, answer), ("2500f", False, []), ("100f", True, []), ("100f", False, []), (None, True, answer), (None, False, []),
                      ("2500f", True, [])],
              f"it begins with all, and once more; answers the same; answers 100M, twice; begins with nothing, answers that, and all: a link by each, the firmware is told "
              f"of a beginning and of news, and only a beginning is answered {got}")
        wrong = []
        for offer in range(256):
            end.say(BEGINS, offer)
            look, both = sim.look(), offer & ALL
            if (look.link(), look.others(), end.heard()) != (best(both), listed(offer) if both else [], answer):
                wrong.append((offer, look.link(), look.others()))
        check(not wrong, f"each of the 256 offers: the best in common, and the PHY lists the offer {wrong[:4]}")

        end.say(ANSWER, ALL)
        sim.do("look")
        wrong = []
        for speed, offer in OFFERS.items():
            sim.do(speed, "nothing")
            said, look = end.heard(), sim.look()
            if (said, look.link(), look.told()) != ([(BEGINS, offer)], best(offer), True):
                wrong.append((speed, said, look.link(), look.told()))
        check(not wrong, f"the port set to each speed and duplex: it says so once, and links at that {wrong}")
        sim.do("auto", "nothing")
        end.heard()
        got = []
        for what in "off", "on", "off", "auto", "on", "test", "tested", "anew", "half a setting", "MAC down", "MAC free", "anew", "auto", "chip reset":
            sim.do(what, "nothing")
            got.append((what, end.heard(), sim.look().link()))
        full, forced = ([(BEGINS, ALL)], "2500f"), "the switch says 0, 0, the PHY 0x021c"
        none = [(BEGINS, 0)], None
        check(got == [("off", *none), ("on", *full), ("off", *none), ("auto", *none), ("on", *full), ("test", *none), ("tested", *full), ("anew", *full),
                      ("half a setting", [], "2500f"), ("MAC down", [], forced), ("MAC free", [], "2500f"), ("anew", [(BEGINS, 0x04)], "100h"), ("auto", *full), ("chip reset", [], "2500f")],
              f"switched off and on, set while it is off, a cable test, and anew; a setting that hasn't started, its MAC's link forced down and free, all three of which "
              f"it doesn't say; that setting started, and all again; and a chip reset, of which it has nothing to say {got}")
        got = []
        for what in "100", "chip reset", "off", "on", "off", "chip reset":
            sim.do(what, "nothing")
            got.append((what, end.heard(), sim.look().link()))
        check(got == [("100", [(BEGINS, 0x0c)], "100f"), ("chip reset", [], "100f"), ("off", *none), ("on", *full), ("off", *none), ("chip reset", *full)],
              f"set to 100M, and a chip reset: it says nothing, and all once it is switched off and on. Switched off, and a chip reset: it begins, with all {got}")


def cages(d, here, there):
    path, cable = os.path.join(d, "module"), ("--cable", f"{ONE}={here},{there}", "--link", f"{ONE}=up")
    speeds = {OFF: 0, TEN: 0x80, USX: 0x80, GIG: 0x10, TWO_AND_A_HALF: 0x20, HUNDRED: 0x08}

    def put_in(eeprom):
        with open(path, "wb") as f:
            f.write(eeprom)
        return *cable, "--sfp", f"1={path}"

    def goes_with(sim, end, want):
        """The modes and offers, of all pairs, where the port has a link, or hasn't, and shouldn't"""
        wrong = []
        for mode, offer in itertools.product(speeds, (0, 0x08, 0x10, 0x20, 0x80, 0x1f, ALL, 0xff)):
            end.say(ANSWER, offer)
            sim.do((mode, OFF, 0))
            link = sim.look().speeds().get(ONE)
            if link != want(mode, offer):
                wrong.append((mode, offer, link))
        return wrong

    def at(speed):
        return {0: None, 0x08: "100", 0x10: "1000", 0x20: "2500", 0x80: "10000"}[speed]
    with End(there, here) as end, Rtlsim(*put_in(module(103))) as sim:
        sim.do("nothing")
        got = [end.heard()]
        for mode in TEN, USX, USX, GIG, TWO_AND_A_HALF, HUNDRED, OFF:
            sim.do((mode, OFF, 0), "nothing")
            got.append(end.heard())
        begins = lambda *offers: [(BEGINS, offer) for offer in offers]
        check(got == [begins(0), begins(0x80), begins(0x80), [], begins(0x10), begins(0x20), begins(0x08), begins(0)],
              f"a module in a cage: nothing out of reset, then the speed of each mode of its SerDes, with each change {got}")
        sim.do((TEN, OFF, 0), "nothing")
        end.heard()
        sim.do((TEN, TEN, 0), (TEN, OFF, 5), "cage's MAC down", "cage's MAC free", "100", "nothing")
        got = end.heard()
        check(got == [], f"the other cage's mode, the register's other bits, the MAC's link forced down and free, and a copper port: nothing that this one has to say {got}")
        sim.do("chip reset", "nothing")
        got = end.heard()
        check(got == begins(0), f"a chip reset, out of which the SerDes is off: nothing any more {got}")
        wrong = goes_with(sim, end, lambda mode, offer: at(speeds[mode] & offer))
        check(not wrong, f"each mode with eight offers of the other end: a link if that has the mode's speed {wrong[:4]}")
    with End(there, here) as end, Rtlsim(*cable) as sim:
        sim.do((TEN, OFF, 0), (GIG, OFF, 0), "nothing")
        got = {offer for _, offer in end.heard()}
        end.say(ANSWER, 0xff)
        got = got, sim.look().speeds().get(ONE)
        check(got == ({0}, None), f"an empty cage: it has nothing to offer in any mode, and no link {got}")
    got, wrong = [], []
    for speed, rate in ("10g", None), ("2g5", None), ("1g", None), ("100m", None), ("1g", 0):
        eeprom = bytearray(mksfp.eeprom(speed, copper=True))
        eeprom[12] = eeprom[12] if rate is None else rate
        with End(there, here) as end, Rtlsim(*put_in(eeprom)) as sim:
            sim.do("nothing", (TEN, OFF, 0), (GIG, OFF, 0), (OFF, OFF, 0), "nothing")
            heard = end.heard()
            got.append(heard)
            own = heard[0][1]
            if rate is None:
                made_for = (own + 1) // 2
                wrong += goes_with(sim, end, lambda mode, offer: at(made_for) if speeds[mode] == made_for and offer & own else None)
    check(got == [begins(0xff), begins(ALL), begins(0x1f), begins(0x0f), begins(0xff)],
          f"copper modules for 10G, 2.5G, 1G, 100M, and one that doesn't say: each offers all up to that, and the SerDes changes nothing of it {got}")
    check(not wrong, f"... with one the port has a link at the module's speed, if the two ends of the cable have any in common {wrong[:4]}")


def on_the_switch(d, here, there):
    sock = os.path.join(d, "ofp")
    with End(there, here) as end, Rtlsim("--ofp", sock, "--cable", f"{P}={here},{there}") as sim:
        ovs, got = Ovs(sock), []

        def after(*message, do=()):
            if message:
                end.say(*message)
            sim.do(*do, "nothing")
            got.append(ovs.sync())
        after()
        after(do=["2500"])
        for offer in 0x10, ALL:
            after(ANSWER, offer)
        for what in "off", "on", "MAC down", "MAC free":
            after(do=[what])
        check(got == [[], [(P, True)], [(P, "deaf")], [(P, False)], [(P, "deaf")], [(P, False)], [(P, "deaf")], [(P, False)]],
              f"--ofp, a port set to 2.5G: down on the switch, as its other end has said nothing; that says 1G, and all: up, but passing nothing, and as usual. So "
              f"when it is switched off, and its MAC's link forced down {got}")

        def cable(pulled):
            ovs.send(12, struct.pack("!B7xI4x6s2x16sII24x", 2, P + 1, ovs.MAC + bytes((P,)), b"port", ovs.down[P], pulled))		# PORT_STATUS: OFPPS_LINK_DOWN
            return ovs.sync(), sim.look().link()
        end.heard()
        got = [cable(True)]
        for offers in 0x10, ALL:
            end.say(BEGINS, offers)
            link = sim.look().link()
            got.append((ovs.sync(), link))
            got += [cable(False)] if offers != ALL else [cable(True), cable(False)]
        got.append(end.heard())
        check(got == [([], None), ([(P, "deaf")], None), ([], None), ([(P, False)], "2500f"), ([], None), ([], "2500f"), [(ANSWER, 0x20)] * 2],
              f"its cable pulled, and the other end set to 1G meanwhile: no link when it is back in, and one once that end has all again. Pulled and back in once more: "
              f"that still holds {got}")


def nobody_listens(here, there):
    cable = "--cable", f"{P}={here},{there}", "--link", f"{P}=up"
    with Rtlsim(*cable) as sim:
        sim.do("nothing")
        with End(there, here) as end:
            sim.do("anew", "nothing")
            os.rename(there, there + "-")		# its name is another socket's now
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as gone:
                gone.bind(there)
            heard = end.heard()
            sim.do("anew", "100", "nothing")
            os.rename(there + "-", there)
            got = heard, end.heard()
            end.say(BEGINS, ALL)
            got = *got, sim.look().link(), end.heard()
        sim.do("anew", "nothing")
    check((got, sim.said) == (([(BEGINS, ALL)], [], "100f", [(ANSWER, 0x0c)]), ""),
          f"no other end, then one, then a socket that nobody has open, and the same one again: what it missed it hears when it begins itself, and rtlsim complains of nothing "
          f"{got} {sim.said!r}")

    with open("/proc/sys/net/unix/max_dgram_qlen") as f:
        room = int(f.read())
    with End(there, here) as end, Rtlsim(*cable) as sim:
        sim.do(*["anew"] * (room + 20), "100h", "1000", "nothing")
        got = end.heard()		# the last one may be among them: it comes as soon as there is room
        sim.do("nothing")
        got += end.heard()
        end.say(ANSWER, ALL)
        link = sim.look().link()
    check(1 < len(got) < room + 20 and set(got[:-1]) == {(BEGINS, ALL)} and got[-1] == (BEGINS, 0x10) and link == "1000f",
          f"{room + 20} times anew for one that doesn't read: {len(got) - 1} of them come, and then what holds in the end: {got[-1:]}, {link}")

    with End(there, here) as end, Rtlsim(*cable) as sim:
        sim.do("look")
        end.heard()
        got = []
        for message in (), (BEGINS,), (BEGINS, 1, 0), (0, 1), (3, 1), (255, 1), (BEGINS,) * 5000:
            end.say(*message)
            look = sim.look()
            got.append((look.link(), look.told(), end.heard()))
        end.say()
        end.say(BEGINS, 0x0c)
        got = got, sim.look().link()
        check(got == ([("1000f", False, [])] * 7, "100f"), f"messages that make no sense: nothing comes of them, and one right behind them counts {got}")


def two(d, here, there):
    def both(port, *args):
        a, b = (Rtlsim("--cable", f"{port}={x},{y}", "--link", f"{port}=up", *args) for x, y in ((here, there), (there, here)))
        a.do("nothing")
        b.do("nothing")
        return a, b

    a, b = both(P)
    wrong = []
    with a, b:
        got = a.look().link(), b.look().link()
        check(got == ("2500f", "2500f"), f"two rtlsims on one cable, and nothing set: 2.5G at both {got}")
        for s, t in itertools.product(OFFERS, repeat=2):
            a.do(s, "nothing")
            b.do(t, "nothing")
            got = a.look().link(), b.look().link()
            if got != (best(OFFERS[s] & OFFERS[t]),) * 2:
                wrong.append((s, t, got))
        check(not wrong, f"each of the {len(OFFERS) ** 2} pairs of their speeds and duplexes: the same at both, the best that they have in common {wrong[:4]}")
        got = []
        b.do("auto", "nothing")
        for what in "100", "chip reset", "off", "on":
            a.do(what, "nothing")
            b.do("nothing")
            got.append((a.look().link(), b.look().link(), b.look().others()))
        check(got == [("100f", "100f", listed(0x0c))] * 2 + [(None, None, []), ("2500f", "2500f", listed(ALL))],
              f"one of them set to 100M, and a chip reset: both keep that link until its PHY has been off and on, as a firmware does it at its start; then 2.5G at both {got}")
        a.do("100", "nothing")
        b.do("auto", "nothing")
        a.look(), b.look()
        a.p.send_signal(signal.SIGKILL)
        a.p.wait()
        look = b.look()
        got = [(look.link(), look.told())]
        b.do("anew", "nothing")
        b.look()
        with Rtlsim("--cable", f"{P}={here},{there}") as c:
            c.do("nothing")
            look = b.look()
            got.append((look.link(), look.told()))
            b.do("10", "nothing")
            c.do("nothing")
            got.append(c.look().speeds())
    with a, b:
        pass
    check(got == [("100f", False), ("2500f", True), {}] and b.said == "",
          f"one is killed: the other keeps what it had; it starts again, where it isn't set to 100M: that counts, and without --link it has no cable {got} {b.said!r}")

    path = os.path.join(d, "module")
    with open(path, "wb") as f:
        f.write(module(103))
    a, b = both(ONE, "--sfp", f"1={path}")
    speeds, wrong = {TEN: "10000", USX: "10000", GIG: "1000", TWO_AND_A_HALF: "2500", HUNDRED: "100", OFF: None}, []
    with a, b:
        for s, t in itertools.product(speeds, repeat=2):
            a.do((s, OFF, 0), "nothing")
            b.do((t, OFF, 0), "nothing")
            got = a.look().speeds().get(ONE), b.look().speeds().get(ONE)
            if got != ((speeds[s],) * 2 if speeds[s] == speeds[t] else (None, None)):
                wrong.append((s, t, got))
    check(not wrong, f"a cable from cage to cage, each of the {len(speeds) ** 2} pairs of their modes: a link at both if the speed is the same {wrong[:4]}")

    got = []
    with Rtlsim(*(x for p, s, t in ((P, here, there), (LAST, there, here)) for x in ("--cable", f"{p}={s},{t}", "--link", f"{p}=up"))) as sim:
        for what in "nothing", "100", "1000", "off", "on", "auto":
            sim.do(what, "nothing", "nothing")
            got.append((sim.look().speeds(), sim.look(LAST).link(), sim.look(LAST).others()))
    want = ("2500", ALL), ("100", 0x0c), ("1000", 0x10), (None, 0), ("1000", 0x10), ("2500", ALL)
    check(got == [({P: speed, LAST: speed} if speed else {}, best(offer), listed(offer)) for speed, offer in want],
          f"ports {P} and {LAST} of one switch on one cable, and the first of them set: they agree, and the other's PHY lists its offer {got}")


def options(d, rtlsim, here, there):
    halt, longest = os.path.join(d, "halt.bin"), os.path.join(d, "x" * (106 - len(d)))		# a UNIX socket's path has 107 characters at most
    long = longest + "x"
    with open(halt, "wb") as f:
        f.write(b"\x00\x40" + HALT)

    def says(*args):
        r = subprocess.run([rtlsim, "--image", halt, "--quiet", *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=PATIENCE)
        return r.returncode, r.stderr.strip()
    wrong = [(given, got) for given in (["4"], ["4="], ["4=a"], ["4=a,"], ["4=,b"], ["=a,b"], ["x=a,b"], ["4x=a,b"], ["10=a,b"], ["-1=a,b"], [f"4={here},{there}", "--cable", f"4={there},{here}"])
             if (got := says("--cable", *given)) != (1, "rtlsim: --cable P=HERE,THERE (physical port 0-9, each once, and two sockets)")]
    got = says("--cable"), says("--cable", f"9={here},{there}")
    check(not wrong and got[0][0] == 1 and got[0][1].startswith("usage: rtlsim") and got[1] == (0, ""),
          f"what isn't a port and two sockets, a port twice, and nothing at all: refused. And port 9, the last: taken {wrong} {got[0][1][:13]!r} {got[1]}")
    got = [says("--cable", f"4={x}", *more) for x, more in ((f"{here},{there}", ["--control", here + "c"]), (f"{long},{there}", []), (f"{here},{long}", []), (f"{halt},{there}", []))]
    check(got == [(1, f"rtlsim: {what}") for what in ("--control takes no --nic, --ofp, --cable or --powercut-after", f"socket path too long: {long}", f"socket path too long: {long}",
                                                      f"cannot listen on {halt}: Address already in use")] and os.path.getsize(halt) == 4,
          f"with --control, with a path of 108 characters, here or there, and with a file there, which stays: refused {got}")
    got = says("--cable", f"4={longest},{there}"), says("--cable", f"4={here},{longest}")
    check(got == ((0, ""),) * 2, f"with one of 107, here or there: taken {got}")
    stream = there + "s"
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(stream)
        s.listen()
        got = says("--cable", f"4={here},{stream}"), os.path.exists(here)
    check(got == ((0, f"rtlsim: cannot send to {stream}: Protocol wrong type for socket"), False),
          f"a socket of another kind at the other end: rtlsim says so, and runs; and when it has ended, its own socket is gone {got}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-ends-") as d:
        Rtlsim.rtlsim, Rtlsim.image = a.rtlsim, os.path.join(d, "image.bin")
        write_image(Rtlsim.image)
        here, there = os.path.join(d, "here"), os.path.join(d, "there")
        copper(here, there)
        cages(d, here, there)
        on_the_switch(d, here, there)
        nobody_listens(here, there)
        two(d, here, there)
        options(d, a.rtlsim, here, there)
    print("test_both_ends: " + ("ALL PASS" if not test_sfp_link.failures else f"{test_sfp_link.failures} FAILED"))
    return 1 if test_sfp_link.failures else 0


if __name__ == "__main__":
    sys.exit(main())
