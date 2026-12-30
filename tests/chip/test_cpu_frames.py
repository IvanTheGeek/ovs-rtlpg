#!/usr/bin/env python3
"""test_cpu_frames.py - the ports that a frame of the CPU's leaves by, and how, without a firmware.

    tests/chip/test_cpu_frames.py [--rtlsim build/rtlsim]

By RTLPlayground's doc/CpuPort.md and rtl837x_nic.c:

- a frame without the CPU tag is switched in its VLAN, or the CPU port's if it
  has none: an address the table knows to its port, others to every member;
  and it leaves with a tag or without, as the VLAN has it for the port;
- with the CPU tag it goes to the ports the tag names, or with ALLOW set where
  it would go anyway, but to no others; with KEEP it leaves as it is;
- one that is switched doesn't leave by a port that spanning tree has disabled,
  blocking or learning, as an RTL8372 has it; one for a port the tag names does;
- one that is too short, too long, or sent while sending is off goes nowhere.

And a neighbour's loop probe is passed on by the chip itself, with the VLAN's
tag to a port that has the VLAN tagged.
"""
import sys
from chip import COPPER, check, results
from test_tables import BY_MAC, WRITE, Tables, entry

P, Q, R = 4, 5, 6			# physical ports, with a link
KNOWN = "02:00:00:00:0a:01"		# at Q, in VLANs 1 and 7
BROADCAST = "ff:ff:ff:ff:ff:ff"
KEEP, ALLOW = 0x0080, 0x8000		# in the CPU tag: a flag, and the ports' mask's top bit
VALID, CPU = 1 << 25, 1 << 9


def vlan(members, untagged):
    """A VLAN table entry; the CPU is in it"""
    return VALID | sum(1 << p for p in untagged) << 10 | CPU | sum(1 << p for p in members)


def frame(dst=BROADCAST, tags=b"", size=60):
    return (bytes.fromhex(dst.replace(":", "")) + b"\x02\0\0\0\0\x99" + tags + b"\x88\xb6" + b"payload").ljust(size, b"\0")


def dot1q(vid):
    return b"\x81\x00" + vid.to_bytes(2, "big")


def cpu_tag(ports, flags=0):
    return b"\x88\x99\x04\x00" + flags.to_bytes(2, "big") + ports.to_bytes(2, "big")


class Cpu(Tables):
    def __init__(self, rtlsim):
        super().__init__(rtlsim, board=COPPER)
        for vid, word in ((1, vlan((P, Q, R), (P, Q, R))), (7, vlan((P, Q), (P,)))):
            self.write(0x5cb8, word)
            self.write(0x5cac, vid << 16 | 3 << 8 | 3)
        for vid in (1, 7):
            self.do(WRITE, BY_MAC, entry(KNOWN, vid, Q, static=1))
        for reg, val in ((0x7844, 0x7fd), (0x7860, 1), *((0x50c0 + 4 * p, 0x3f8) for p in (P, Q, R)), (0x5310, 0xfffff)):
            self.write(reg, val)			# the NIC's room for sending, sending on; isolation; every port forwards
        self.pvid(1)
        for p in (P, Q, R):
            self.link(p)
        self.nic_capture()

    def pvid(self, vid):
        """The VLAN of every port's untagged frames, the CPU's among them"""
        for r in range(0x4e1c, 0x4e30, 4):
            self.write(r, vid << 12 | vid)

    def sent(self):
        return {p: f for _, p, f in self.nic_read()}

    def send(self, f):
        """As the firmware does: a descriptor and the frame, by DMA, and the command. {port: the frame that left there}"""
        at = 0x8000 | (self.read(0x7890) & 0x7ff) * 8
        self.poke("x:0x100", bytes((0, 0, 0, 0, len(f) & 0xff, len(f) >> 8, 0, 0)) + f)
        self.sfr(*zip(range(0xb3, 0xb8), (0x00, 0x01, at & 0xff, at >> 8, (len(f) + 15) // 8 & 0xff)))
        self.write(0x7850, 1)
        return self.sent()


def switched(rtlsim):
    with Cpu(rtlsim) as c:
        plain, tagged = frame(), frame(tags=dot1q(7), size=64)
        check(c.send(plain) == {P: plain, Q: plain, R: plain}, "a broadcast without a tag, in VLAN 1: out of every port, without one")
        check(c.send(tagged) == {P: plain, Q: tagged}, "one with a tag for VLAN 7: to its two ports, without the tag where the VLAN is untagged")
        check(c.send(frame(KNOWN)) == {Q: frame(KNOWN)}, "to an address that the table has: to its port alone")
        c.pvid(7)
        check(c.send(plain) == {P: plain, Q: tagged}, "a broadcast without a tag, with the CPU's port in VLAN 7: with the tag where the VLAN is tagged")


def told(rtlsim):
    with Cpu(rtlsim) as c:
        def with_tag(*a, dst=BROADCAST, tags=b""):
            return frame(dst, cpu_tag(*a) + tags, 68 + len(tags))
        plain = frame()
        check(c.send(with_tag(1 << P | 1 << R)) == {P: plain, R: plain}, "with the CPU tag: to the two ports it names, and the tag is gone")
        check(c.send(with_tag(1 << P, dst=KNOWN)) == {P: frame(KNOWN)}, "to that port also if the table has the address at another")
        check(c.send(with_tag(ALLOW | 1 << P | 1 << Q)) == {P: plain, Q: plain}, "with ALLOW, a broadcast: to the ports that are allowed")
        got = c.send(with_tag(ALLOW | 1 << Q, dst=KNOWN)), c.send(with_tag(ALLOW | 1 << P, dst=KNOWN))
        check(got == ({Q: frame(KNOWN)}, {}), "with ALLOW, to an address that the table has: to its port if it is allowed, else nowhere")
        tagged = frame(tags=dot1q(7), size=64)
        check(c.send(with_tag(1 << P | 1 << Q, tags=dot1q(7))) == {P: plain, Q: tagged}, "with a VLAN tag too: that leaves as the VLAN has it")
        check(c.send(with_tag(1 << P | 1 << Q, KEEP, tags=dot1q(7))) == {P: tagged, Q: tagged}, "and with KEEP as it is, at both")
        c.pvid(7)
        got = c.send(with_tag(1 << Q)), c.send(with_tag(1 << Q, KEEP))
        check(got == ({Q: tagged}, {Q: plain}), "without one, at a port that has the VLAN tagged: it gets the tag, but with KEEP none")


def blocked(rtlsim):
    with Cpu(rtlsim) as c:
        def states(port, s):
            """MSTP_STATES: 0 disabled, 1 blocking, 2 learning, 3 forwarding; every other port forwards"""
            c.write(0x5310, 0xfffff & ~(3 << 2 * port) | s << 2 * port)
        count = lambda: int(c.cmd("nic stats").split("tx_dropped ")[1].split()[0])
        plain, known = frame(), frame(KNOWN)
        allowed, named = (frame(tags=cpu_tag(p), size=68) for p in (ALLOW | 1 << P | 1 << Q, 1 << P | 1 << Q))
        for s, name in enumerate(("disabled", "blocking", "learning")):
            states(Q, s)
            got = c.send(plain), c.send(known), count()
            check(got == ({P: plain, R: plain}, {}, s + 1),
                  f"a port that is {name}: a broadcast goes to the others, a frame to an address there nowhere, "
                  f"and that is counted {[sorted(x) for x in got[:2]]}")
            got = c.send(allowed), c.send(named)
            check(got == ({P: plain}, {P: plain, Q: plain}),
                  f"with the CPU tag: with ALLOW not there either, but if the tag names it, as for a BPDU {[sorted(x) for x in got]}")
        states(R, 1)
        got = c.send(plain), c.send(known)
        check(got == ({P: plain, Q: plain}, {Q: known}),
              f"that port forwards again, and another blocks: a broadcast and the other frame leave by it {[sorted(x) for x in got]}")
        c.write(0x5310, 0)
        got = c.send(plain), c.send(named), count()
        check(got == ({}, {P: plain, Q: plain}, 4),
              f"no port forwards: a broadcast goes nowhere, and that is counted; the frame that names its ports leaves "
              f"{[sorted(x) for x in got[:2]]}")
        every = range(9)
        c.write(0x5cb8, vlan(every, every))
        c.write(0x5cac, 1 << 16 | 3 << 8 | 3)
        for p in every:
            c.link(p)
        got = []
        for p in every:
            states(p, 1)
            got.append(sorted(c.send(plain)))
        check(got == [[q for q in every if q != p] for p in every], f"each of the nine ports blocks in turn: a broadcast leaves by the other eight {got[0]}")


def dropped(rtlsim):
    with Cpu(rtlsim) as c:
        count = lambda: int(c.cmd("nic stats").split("tx_dropped ")[1].split()[0])
        got = c.send(frame()[:13]), c.send(frame(size=2041)), count()
        check(got == ({}, {}, 2), f"13 bytes, and 2041: dropped, and counted ({got[2]})")
        check(len(c.send(frame(size=1556))) == 3, "1556 bytes, the firmware's longest: sent")
        c.write(0x7860, 0)
        got = c.send(frame()), count()
        check(got == ({}, 3), f"sending is off: dropped, and counted ({got[1]})")
        c.write(0x7860, 1)
        check(len(c.send(frame())) == 3, "on again: sent")


def probe(rtlsim):
    with Cpu(rtlsim) as c:
        c.pvid(7)
        c.write(0x106c, 0x21)				# loop detection on, and periodic
        c.sent()
        mine = lambda tags=b"": (b"\xff" * 6 + b"\x00\xe0\x4c\0\0\0" + tags + b"\x88\x99\x23" + b"\x11" * 6).ljust(60 + len(tags), b"\0")
        c.nic_inject(P, mine())
        got = c.sent()
        check(got == {Q: mine(dot1q(7))}, f"a neighbour's loop probe: to the VLAN's other port, with its tag {sorted(got)}")


if __name__ == "__main__":
    sys.exit(results("test_cpu_frames", switched, told, blocked, dropped, probe))
