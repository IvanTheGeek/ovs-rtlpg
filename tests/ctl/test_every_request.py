#!/usr/bin/env python3
"""test_every_request.py - rtlsim --control: each request, in each of its forms, and what a wrong one gets.

    tests/ctl/test_every_request.py [--rtlsim build/rtlsim]

The other tests drive rtlsim by these requests, which src/ctl/control.h
describes. Here each is asked for itself: its reply, and what it did, seen
by other means (the program's memory, a switch register read as a firmware
reads it, a frame, a file). Then:
- a wrong one gets an err that says what is wrong with it, and does nothing:
  every state that can be asked for is the same after all of them. So does a
  number that is too large, or an address past the end of its space;
- what a chip reset and a power cut keep, and what they don't; the files of
  the command line are read once, so a power cut needs none of them;
- several requests in one packet, one in two, and a CR at the end of a line;
- how rtlsim ends: by quit, by a client that goes away, or at the start, if
  the map or the socket is no good;
- control.h describes every request that there is, and each was asked here.

No firmware: the program is a few lines of 8051 code, which send back what
comes in by the UART and count it, and the map has a few symbols for it.
"""
import argparse, json, os, re, socket, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from rtlsim_ctl import Halted, Sim, SimError

BOARD = os.path.join(HERE, "../../boards/swgt024_v2_0_unmanaged.json")
P, Q = 4, 5			# physical ports, copper
PROGRAM = bytes.fromhex("".join((
    "75 98 50",			# 100        mov SCON,#50h	the UART receives
    "30 98 fd",			# 103  wait: jnb RI,wait
    "c2 98",			# 106  got:  clr RI
    "e5 99 ff",			# 108        mov A,SBUF; mov R7,A
    "f5 99",			# 10b        mov SBUF,A
    "05 30",			# 10d        inc count
    "90 02 00",			# 10f        mov DPTR,#total
    "e0 24 01 f0",		# 112        movx A,@DPTR; add A,#1; movx @DPTR,A
    "a3 e0 34 00 f0",		# 116        inc DPTR; the same with its high byte and the carry
    "bf 21 02 80 fe",		# 11b        '!': sjmp to itself, which is a halt
    "bf 42 0d",			# 120        'B':
    "75 96 01 12 40 00",	# 123        mov PSBANK,#1; lcall banked
    "90 40 00 e4 93 80 d3",	# 129        mov DPTR,#banked; clr A; movc A,@A+DPTR; sjmp wait
    "bf 52 d0",			# 130        'R', or back to wait: a chip reset
    "75 a2 00 75 a3 24 75 a4 00 75 a5 00 75 a6 00 75 a7 01 75 a0 03",
    "00 80 fd")))		# 148        nop; sjmp to it, until the reset comes
BANKED = bytes.fromhex("22 31 32 33")		# in bank 1, at 4000h: ret, and three bytes
MAP = """
Area                                    Addr        Size        Decimal Bytes (Attributes)
CSEG                                00000100    0000004B =          75. bytes (REL,CON,CODE)

C:   00000103  _wait                              program
C:   00000106  _got                               program

BANK1                               00014000    00000004 =           4. bytes (REL,CON,CODE)

C:   00014000  _banked                            program

XSEG                                00000200    00000010 =          16. bytes (REL,CON,XDATA)

D:   00000200  _total                             program
D:   00000200  _alias                             program
D:   00000202  _four                              program

Area                                    Addr        Size        Decimal Bytes (Attributes)
XSEG                                00000200    00000010 =          16. bytes (REL,CON,XDATA)

D:   00000210  _end                               program
D:   00000202  _four                              program
D:   00000209  _rest                              program
D:   00000206  _three                             program

DSEG                                00000030    00000002 =           2. bytes (REL,CON)

     00000030  _count                             program
     00000031  _idle                              program

BSEG                                00000000    00000001 =           1. bytes (REL,CON,BIT)

     00000000  _flag                              program
"""
LISTING = "      014000 22                    1 	ret\n      014001 31 32 33              2 	ret\n"	# for --check-banks
LOOP = b"\x00\x80\xfd"		# nop, sjmp to it: a program that reads nothing
IDLE = b"\x43\x87\x01\x80\xfb"	# orl PCON,#1, sjmp to it: one that sleeps, which takes the simulator no time
SWITCH = {**{0x50c0 + 4 * p: 0x3f8 for p in range(3, 9)},		# isolation: each may send to all
          0x4e1c: 0x001001, 0x4e20: 0x001001, 0x4e24: 0x001001, 0x4e28: 0x001001, 0x4e2c: 0x001001,	# PVID 1
          0x5cb8: 1 << 25 | 0x1f8 << 10 | 0x3f8, 0x5cac: 1 << 16 | 3 << 8 | 3,			# VLAN 1 on every port
          0x7848: 0x4ff, 0x785c: 1, 0x7844: 0x7fd, 0x7860: 1, 0x5310: 0xfffff}	# the CPU's rings, both on; every port forwards
MACS = b"\xff" * 6 + b"\x02\0\0\0\0"
LISTS = "uart read", "nic capture read", "checks", "reg dump", "table dump vlan", "table dump l2", "holds"
failures = 0
asked = {}			# the requests, and whether the last reply was an err


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


class Ctl(Sim):
    """rtlsim with the program, or another, paused at its start"""
    files = None

    def __init__(self, rtlsim, *args, image="program.bin", board=BOARD, quiet=True, **kw):
        super().__init__(os.path.join(self.files, image), board=board, map=os.path.join(self.files, "program.map"),
                         rtlsim=rtlsim, args=["--quiet", *args] if quiet else args, **kw)

    def ask(self, line):
        """The reply as it is, and the lines of one that is a list"""
        self.s.sendall(line.encode("latin-1") + b"\n")
        r = self._line()
        asked[line] = r.startswith("err")
        return [r, *(self._line() for _ in range(int(r[3:])))] if line in LISTS else r

    def cmd(self, line):
        asked[line] = False
        return super().cmd(line)

    def sfr(self, *writes):
        for s, v in writes:
            self.poke(f"s:{s:#x}", [v])

    def write(self, addr, val):
        """A switch register, as a firmware does it (src/sys/switch_core.h)"""
        self.sfr(*zip((0xa2, 0xa3, 0xa4, 0xa5, 0xa6, 0xa7, 0xa0), (*addr.to_bytes(2, "big"), *val.to_bytes(4, "big"), 3)))

    def read(self, addr):
        self.sfr(*zip((0xa2, 0xa3, 0xa0), (*addr.to_bytes(2, "big"), 1)))
        return int.from_bytes(b"".join(self.peek(f"s:{s:#x}", 1) for s in range(0xa4, 0xa8)), "big")

    def phy(self, phy, dev, reg):
        self.sfr(*zip((0xc2, 0xc3, 0xc4, 0xa5, 0xa0), (reg >> 8, reg & 0xff, dev << 3, phy, 9)))
        return int.from_bytes(self.peek("s:0xa6", 1) + self.peek("s:0xa7", 1), "big")

    def speed(self, p):
        """The code of the speed that a port has a link with"""
        speeds = self.read(0x63f4) << 32 | self.read(0x63f0)
        return speeds >> 4 * p & 15 if self.read(0x63e8) >> (16 + p if p < 8 else p) & 1 else None

    def cages(self):
        """A module in both of the board's SFP cages, whose ports are 8 and 3, and their SerDes set to 1G: a later rtlsim wants both for a link"""
        for slot in 1, 2:
            self.cmd(f"sfp {slot} {bytes(256).hex()}")
        self.write(0x7b20, 4 << 5 | 4)

    def flash(self, cmd, addr=None, data=b"", ms=0.02):
        """A write command to the flash, and the status some time after it (src/sys/flashctl.h)"""
        self.sfr((0xb2, cmd), *((0xac + i, b) for i, b in enumerate(data)), (0x9e, 8 | len(data) | (0x10 if addr is None else 0)),
                 *zip((0xab, 0xaa, 0xa9), (addr or 0).to_bytes(3, "big")), (0x80, 4))
        self.run(ms)
        return self.status()

    def status(self):
        """Bit 0: the flash is busy, bit 1: it takes a write"""
        self.sfr((0xb1, 5), (0x9e, 0x11), (0x80, 4))
        self.run(0.002)
        return self.peek("s:0xac", 1)[0] & 3

    def modules(self):
        """The I2C buses with an SFP module's EEPROM, and its bytes 3 to 6 (src/sys/i2c.h)"""
        found = {}
        self.write(0x420, 3)
        for bus in range(8):
            self.write(0x418, 1 << 20 | 3 << 16 | bus << 10 | 0x50 << 3 | 1)
            if not self.read(0x418) & 2:
                found[bus] = self.read(0x424).to_bytes(4, "little")
        return found

    def send(self, f, ports):
        """A frame of the CPU's, to these ports, by the CPU tag (src/sys/nic.h)"""
        f = f[:12] + b"\x88\x99\x04\0\0\0" + sum(1 << p for p in ports).to_bytes(2, "big") + f[12:]
        at = 0x8000 | (self.read(0x7890) & 0x7ff) * 8
        self.poke("x:0x300", bytes((0, 0, 0, 0, len(f), 0, 0, 0)) + f)
        self.sfr(*zip(range(0xb3, 0xb8), (0x00, 0x03, at & 0xff, at >> 8, (len(f) + 15) // 8)))
        self.write(0x7850, 1)

    def state(self):
        """All that can be asked for without changing it"""
        return [self.ask(q) for q in ("time", "nic stats", "checks", "reg dump", "table dump vlan", "table dump l2", "holds",
                                      "flash read 0 65536", "peek x:0 65536", "peek i:0 256")]


def answers(sim, what, text):
    """Each request in the text gets the reply that stands after it; one that ends in ... is only its beginning"""
    lines, wrong = [l.strip().split(" -> ") for l in text.strip().split("\n")], []
    for line, want in lines:
        got = sim.ask(line)
        if got != want and not (want.endswith("...") and got.startswith(want[:-3])):
            wrong.append(f"{line}: {got}, not {want}")
    check(not wrong, f"{what}: {len(lines)} requests, each with its reply {wrong or ''}")


def running(rtlsim):
    with Ctl(rtlsim) as sim:
        answers(sim, "time, and a run to the µs", """
            time -> ok 0 0.000
            run 1 -> ok 1.000
            run 0.5 -> ok 1.500
            run 12.345 -> ok 13.845
            run 2. -> ok 15.845
            run 0 -> ok 15.845""")
        cycles, us = sim.time()
        check(us == 15845 and 0 <= cycles - us * 31.25 < 8, f"time's cycles are 31.25 a µs: {cycles} at {us} µs")

        count = lambda: sim.peek("count", 1)[0]
        got = []
        for loc in ("got", "_got", "0x106", "262", "c:0x106", "c:got", "b0:0x106", "b5:0x106"):
            sim.uart_write("x")
            n = count()
            hit = sim.run_until_pc(loc, 5)
            got.append((hit is not None, count() - n, sim.run_until_pc(loc, 1), count() - n))
        check(got == [(True, 0, None, 1)] * 8,
              f"run until pc: before that instruction, by its name or address in {len(got)} forms, and from there not at once again {sorted(set(got))}")
        got = []
        for loc, there in ("banked", 1), ("b1:0x4000", 1), ("0x4000", 1), ("c:banked", 1), ("b2:0x4000", 0), ("b1:0x4001", 0):
            sim.uart_write("B")
            got.append((sim.run_until_pc(loc, 2) is not None) == there)
            sim.run(1)
        check(all(got), f"in a bank: at that bank's address, not at another's {got}")

        sim.uart_read()
        sim.uart_write("a b/c\x00d.\tA\\e\n")
        got = [sim.ask(f"run until uart=/{r}/ max 9").split()[1] + " " + sim.uart_read()[-1][1]
               for r in (r"a b", r"^\/c", r"^d\.\t\x41$", r"^\\")]
        check(got == ["hit a b", "hit /c", "hit \0d.\tA", "hit \\"],
              f"run until uart: at the byte that completes it; a blank, \\/, \\t, \\xHH, \\. and \\\\ in it, and NULs are no part of it {got}")
        sim.uart_write("two\nlines")
        t = sim.run_until_uart("two\nl"), sim.run_until_uart("o\nl"), sim.time()[1]
        check(t[0] == t[1] == t[2] and sim.run_until_uart("nothing", 3) is None and sim.time()[1] == t[0] + 3000,
              f"over the end of a line; at once if it is there already; and no further than max {t}")
        sim.uart_read()

        sim.poke("total", b"\xff\x01")
        got = []
        for loc, op, v, want in ("total", "==", 0x201, 0x201), ("total", "!=", 0x201, 0x202), ("total", ">", 0x203, 0x204), ("total", "&", 8, 0x208), \
                ("total/1", "==", 9, 0x209), ("x:0x200/2", "==", 0x20a, 0x20a), ("x:0x200", "==", 11, 0x20b), ("x:total", "==", 0x20c, 0x20c):
            sim.uart_write("x" * 9)
            hit = sim.run_until(loc, op, v, 9)
            got.append(hit is not None and int.from_bytes(sim.peek("total", 2), "little") == want)
            at = sim.run_until(loc, op, v, 9)
            got.append(at == hit)
            sim.powercut()
            sim.run(1)
            sim.poke("total", want.to_bytes(2, "little"))
        check(all(got), f"run until a value: ==, !=, > and &, of the symbol's size or the one that is asked for; at once if it is so {got}")
        sim.poke("total", b"\xfe\xff")
        sim.poke("four", b"\x04\x03\x02\x01")
        sim.poke("three", b"\x07\x01\x01")
        sim.poke("count", b"\x50\x01")
        sim.uart_write("xx")
        got = [sim.run_until(*a) is not None for a in (("total", "<", 2, 5), ("four", "==", 0x01020304, 1), ("three", "==", 7, 1), ("total/4", "==", 0x03040000, 1),
                                                      ("i:0x30/2", "==", 0x152, 1), ("total", "<", 0, 1), ("four", ">", 0x01020304, 1))]
        check(got == [True] * 5 + [False] * 2, f"<, over two bytes, four at once, one of a symbol of three, in the processor's own RAM, and not if it isn't so {got}")

        sim.uart_write("!")
        t = sim.ask("run 5")
        got = [sim.ask("run " + q) for q in ("5", "until pc=got", "until uart=/nothing/", "until count == 99")]
        check(t.startswith("ok halt ") and got == [t] * 4, f"sjmp to itself is a halt, which every run says {[t] + got}")
        try:
            sim.run(1)
            got = "no"
        except Halted as e:
            got = str(e)
        check(t == "ok halt " + got, f"and the client raises Halted: {got}")


    with Ctl(rtlsim, image="idle.bin") as sim:
        got = [sim.ask("run until " + q) for q in ("pc=got", "uart=/a/", "total == 9")]
        check(got == [f"ok timeout {n}0000.000" for n in (6, 12, 18)], f"without max, a minute {got}")


def cut_up(rtlsim):
    """The same input at the same times, with the runs in one piece and in many"""
    got = []
    for ms in 3, 0.007, 0.5:
        with Ctl(rtlsim) as sim:
            sim.uart_write("a")
            sim.run(0.333)
            sim.powercut()			# firmware time isn't at the end of a slice here
            sim.uart_write("bcd\nef\n")
            while sim.time()[1] < 3333:
                sim.run(min(ms, (3333 - sim.time()[1]) / 1000))
            got.append((sim.uart_read(), sim.peek("total", 2)))
    check(got[0] == got[1] == got[2] and [x[1] for x in got[0][0]] == ["a", "bcd", "ef"], f"however a test cuts up a run, a byte comes in at the same time {got}")


def memory(rtlsim):
    with Ctl(rtlsim) as sim:
        answers(sim, "sym: the space, the address, and the size, to the next one of its area or the area's end", """
            sym wait -> ok c 0x0103 3
            sym _got -> ok c 0x0106 69
            sym banked -> ok b1 0x4000 4
            sym total -> ok x 0x0200 2
            sym alias -> ok x 0x0200 2
            sym four -> ok x 0x0202 4
            sym three -> ok x 0x0206 3
            sym rest -> ok x 0x0209 7
            sym end -> ok x 0x0210 0
            sym count -> ok i 0x0030 1
            sym flag -> ok b 0x0000 1""")
        answers(sim, "peek and poke in every space, by address or by name", """
            peek total 3 -> ok 000000
            poke total 010aFf -> ok
            peek x:0x200 4 -> ok 010aff00
            peek 0x103 3 -> ok 3098fd
            peek c:0x103 3 -> ok 3098fd
            peek c:wait 3 -> ok 3098fd
            peek b0:0x103 3 -> ok 3098fd
            peek b3:0x103 3 -> ok 3098fd
            peek 259 3 -> ok 3098fd
            peek banked 4 -> ok 22313233
            peek b1:0x4000 4 -> ok 22313233
            peek b2:0x4000 4 -> ok ffffffff
            poke i:0x40 0102 -> ok
            peek i:0x3f 4 -> ok 00010200
            peek i:0xff 1 -> ok 00
            poke i:0xff 33 -> ok
            peek i:0xff 1 -> ok 33
            poke count 77 -> ok
            peek i:0x30 1 -> ok 77
            poke s:0x8d 5a -> ok
            peek s:0x8d 1 -> ok 5a
            peek x:0xffff 1 -> ok ...""")
        sim.poke("four", b"\x01\x02\x03\xff")
        got = sim.peek_sym("four"), sim.peek_sym("four", 1), sim.read_struct("four", [("a", "B"), ("b", "H"), ("c", "b")]), \
            sim.read_struct("four", [("a", "B")], count=2, offset=1)
        check(got == (b"\1\2\3\xff", b"\1", {"a": 1, "b": 0x302, "c": -1}, [{"a": 2}, {"a": 3}]) and sim.peek("total", 0) == b"",
              f"the client's peek_sym() and read_struct(), and no bytes if none are asked for {got}")


def uart(rtlsim):
    with Ctl(rtlsim) as sim:
        answers(sim, "uart write", r"""
            uart write -> ok
            uart write hex: -> ok
            uart write  hex:zz\r\n -> ok
            uart write hex:410d0A00fF09 -> ok
            uart write  a\x42\\c\td\re~\x7f\n -> ok
            uart write \x4g\xg4\q\x4 -> ok
            run 4 -> ok 4.000""")
        got = [re.sub(r"^[0-9]+\.[0-9]{3}", "T", l) for l in sim.ask("uart read")], sim.ask("uart read")
        check(got == (["ok 4", "T  hex:zz", "T A", "T \\x00\\xff\t aB\\\\c\tde~\\x7f", "T+ \\\\x4g\\\\xg4\\\\q\\\\x4"], ["ok 0"]),
              f"uart read: the lines, CRs gone, \\ and what isn't printed as \\\\ and \\xHH, the last one unfinished; and then nothing {got}")
        got = []
        for text in r"\r", r"\n", r"\t", r"\\", r"\x41", r"\xFf", "hex:80", "z":
            sim.cmd("uart write " + text)
            sim.run(1)
            got.append(sim.peek("i:7", 1))		# the program's R7: the last byte that came
        sim.uart_read()
        check(b"".join(got) == b"\r\n\t\\A\xff\x80z", f"the bytes that come in for them {got}")
        sim.uart_write("ab")
        sim.run(1)
        first = sim.uart_read()
        sim.uart_write(b"c\nd\x80\\")
        sim.run(1)
        got = [(text, done) for _, text, done in first + sim.uart_read()]
        check(got == [("ab", False), ("c", True), ("d\x80\\", False)], f"the rest of an unfinished line is in the next read; text and bytes by the client {got}")
        sim.uart_write("x\ny")
        sim.run(1)
        t = sim.time()[1]
        sim.uart_write("z")
        sim.run(1)
        got = sim.uart_read()
        check([x[0] > y for x, y in zip(got, (0, t - 1000))] == [True] * 2 and got[1][0] < t and "".join(x[1] for x in got) == "xyz",
              f"a line's time is its first byte's {got}")
        sim.uart_write("q\nr")
        sim.run(1)
        check(sim.uart_text() == "q\nr", "the client's uart_text() joins them")
    with Ctl(rtlsim) as sim:
        sim.write(0x1234, 5)
        sim.write(0x1234, 6)
        got = sim.checks()
        check(len(got) == 1 and got[0][:2] == (0, "unmodelled") and got[0][2].startswith("unmodelled reg 1234") and "(W 00000005)" in got[0][2],
              f"checks: the first access to a register that isn't modelled {got}")
    lost = "uart: received 0x61 lost, reception off (REN)"
    for quiet in True, False:
        sim = Ctl(rtlsim, image="loop.bin", quiet=quiet, stderr=subprocess.PIPE)
        sim.uart_write("a")
        sim.run(1)
        got = [x for x in sim.checks() if x[1] != "unmodelled"]
        sim.close()
        said = sim.p.stderr.read().decode()
        sim.p.stderr.close()
        check([x[1:] for x in got] == [("uart-lost", lost)] and 0 < got[0][0] < 1000 and said.count(lost) == (not quiet),
              f"checks: a byte that nothing was ready for, and when; {'with' if quiet else 'without'} --quiet: {got} {said!r}")


def frame(n, kind=b"\x88\xb5", size=60):
    """A broadcast from the address that ends in n"""
    return (MACS + bytes((n,)) + kind + bytes((n,)) * 60)[:size]


def frames(rtlsim):
    with Ctl(rtlsim, "--nic-rx-ring", "100") as sim:
        stats = lambda: tuple(int(n) for n in re.findall(r"[0-9]+", sim.cmd("nic stats")))
        full = lambda: [x[1] for x in sim.checks()].count("nic-rx-full")
        done = lambda: sim.write(0x784c, 1)			# the firmware is done with a frame

        def setup():
            for r in SWITCH.items():
                sim.write(*r)
        got = [sim.nic_inject(P, frame(1)), stats()[:5]]
        sim.link(P)
        sim.link(Q)
        setup()
        sim.write(0x785c, 0)		# the NIC is off
        got += [sim.nic_inject(P, frame(1)), stats()[:5]]
        setup()
        sim.write(0x5cb8, 0)
        sim.write(0x5cac, SWITCH[0x5cac])			# no VLAN has the CPU
        got += [sim.nic_inject(P, frame(1)), stats()[:5]]
        setup()
        got += [sim.nic_inject(P, frame(1)), stats()[:5], sim.nic_inject(P, frame(1)), stats()[:5]]
        check(got == [False, (0, 0, 0, 0, 0), False, (0, 1, 1, 0, 0), False, (0, 2, 1, 1, 0), True, (1, 2, 1, 1, 0), False, (1, 3, 1, 1, 1)],
              f"nic inject: dropped without a link, with the NIC off, in a VLAN without the CPU; taken; dropped with its ring full. nic stats counts each {got}")
        used, limit = stats()[7:]
        done()
        check((used, limit) == (10, 100 // 8) and stats()[7:] == (0, limit), f"and has the ring's use: {used} of {limit}, and none once the frame is read")
        got = [full()]
        for _ in range(3):
            sim.nic_inject(P, frame(1))
            got.append(full())
        sim.powercut()
        setup()
        for more in 40, 0, 0:			# the first is larger than the ring
            sim.nic_inject(P, frame(1) + bytes(more))
            got.append(full())
        done()
        check(got == [1, 1, 2, 2, 3, 3, 4], f"checks has the full ring once, until a frame has fitted or the power was off {got}")

        igmp = lambda at=12, b=8, size=60: sim.nic_inject(P, (MACS + b"\x01\x08\x00\x46" + bytes(8) + b"\x02" + bytes(36))[:at] + bytes((b,))
                                                          + (MACS + b"\x01\x08\x00\x46" + bytes(8) + b"\x02" + bytes(36))[at + 1:size])
        sim.write(0x5cb8, 0)
        sim.write(0x5cac, SWITCH[0x5cac])
        got = []
        for trap in 0x15, 0x28, 0x2a, 0x3f:
            sim.write(0x52a0 + 4 * P, trap)
            got.append(igmp())
            done()
        got += [igmp(size=24), igmp(size=23), igmp(12, 9), igmp(13, 6), igmp(23, 17)]
        check(got == [False, False, True, True, True, False, False, False, False], f"IGMP comes to the CPU by the port's trap, whatever the VLAN, and nothing else does {got}")
        done()
        setup()

        sim.send(frame(4), [P])
        before, sent = sim.nic_read(), stats()[5]
        sim.nic_capture()
        sim.send(frame(5), [P, Q])
        t = sim.time()[1]
        sim.run(1)
        sim.send(frame(6), [0, P, 6])		# no link at two of them
        sim.nic_capture(False)
        sim.send(frame(7), [P])
        got = sim.ask("nic capture read"), sim.ask("nic capture read")
        at = f"{t // 1000}.{t % 1000:03d}", f"{t // 1000 + 1}.{t % 1000:03d}"
        want = [f"{at[0]} {p} {frame(5).hex()}" for p in (P, Q)] + [f"{at[1]} {P} {frame(6).hex()}"]
        check(before == [] and got == (["ok 3", *want], ["ok 0"]), f"nic capture: what the CPU sends by a port with a link, from on to off, once {[x[:30] for x in got[0]]}")
        check((sent, stats()[5]) == (1, 5), f"and nic stats counts what left, by each port {stats()}")

        sim.nic_capture()
        sim.write(0x1074, 1000 << 16 | 1)	# loop detection: a probe each ms, on
        sim.write(0x106c, 0x21)
        sim.run(5)
        probes, before = {p: f for _, p, f in sim.nic_read()}, stats()[0]
        got = [sim.nic_inject(Q, probes[P][:n]) for n in (14, 15, 60)] if P in probes else []
        check(sorted(probes) == [P, Q] and got[1:] == [True, True] and sim.read(0x1090) == 1 << P | 1 << Q and stats()[0] - before == got[0],
              f"loop detection's probes are captured too; one that comes back is a loop, and nothing for the CPU {got}")
        sim.nic_capture(False)
        sim.run(5)
        done()
        before, got = stats()[0], [sim.nic_read()]
        for f in frame(0x23), frame(0x24, b"\x88\x99"):
            got.append(sim.nic_inject(P, f))
            done()
        check(got == [[], True, True] and stats()[0] - before == 2, f"none is captured any more; and a frame that is nearly one is the CPU's {got}")

    with Ctl(rtlsim) as sim:
        got = []
        for last in 0x3ff, 0x4ff, 0x7ff:
            sim.write(0x7848, last)
            got.append(int(sim.cmd("nic stats").split("/")[1]))
        check(got == [1024, 1280, 1280], f"without --nic-rx-ring the ring is as large as the firmware makes it, up to 10 KiB: {got} slots of 8 bytes")


def learned(rtlsim):
    with Ctl(rtlsim) as sim:
        for r in SWITCH.items():
            sim.write(*r)
        sim.write(0x4e1c + 4 * (P >> 1), 0x222 << 12 | 0x111)		# the PVIDs of Q and P
        for p in P, Q, 7:
            sim.link(p)
        want = {}
        for n, p, f, vid in ((1, P, {}, 0x111), (2, Q, {}, 0x222), (3, 7, {}, 1), (4, 6, {}, None), (5, P, {"kind": b"\x81\x00\x61\x23\x88\xb5"}, 0x123),
                             (6, P, {"kind": b"\x81\x00\x61\x23", "size": 16}, 0x123), (7, P, {"kind": b"\x81\x00\x61", "size": 15}, 0x100), (8, P, {"size": 14}, 0x111),
                             (9, P, {"size": 13}, None), (10, P, {"kind": b"\x81\x37\x61\x23"}, 0x111), (11, P, {"kind": b"\x88\x00\x61\x23"}, 0x111)):
            sim.nic_inject(p, frame(n, **f))
            if vid:
                want[n] = vid, p
        for closed in P, Q:
            sim.write(0x5310, 0xfffff & ~(3 << 2 * closed))
            for p in P, Q:
                n = 16 * closed + p
                sim.nic_inject(p, frame(n))
                if p != closed:
                    want[n] = {P: 0x111, Q: 0x222}[p], p
        r = sim.ask("table dump l2")
        got = {int(a, 16) & 0xff: (int(b, 16) >> 16 & 0xfff, (int(c, 16) & 3) << 2 | int(b, 16) >> 30) for _, a, b, c in (l.split() for l in r[1:])}
        check(got == want and r[0] == f"ok {len(want)}", f"a port with a link that forwards learns an address, in the frame's VLAN or the port's {got}")
        place = lambda l: int(l.split()[0], 16)
        check(len(r[1].split()) == 4 and sorted(r[1:], key=place) == r[1:] and "00000001 21110200 0000001d" in [l.split(" ", 1)[1] for l in r[1:]],
              f"table dump l2 has them by their place, in the table's words {r[:3]}")


def links(rtlsim):
    with open(BOARD) as f:
        board = json.load(f)
    next(p for p in board["ports"] if p["phys"] == P)["speed"] = "10g"
    fast = os.path.join(Ctl.files, "fast.json")
    with open(fast, "w") as f:
        json.dump(board, f)
    with Ctl(rtlsim, board=fast) as sim:
        got = [sim.speed(P)]
        for how in ("up 10m", "up 100m", "up 1g", "up 2g5", "up 1G", "up", "down", "up 2G5", "down"):
            sim.cmd(f"link {P} {how}")
            got.append(sim.speed(P))
        check(got == [None, 0, 1, 2, 5, 2, 2, None, 5, None], f"link: the port has it at that speed, 1G if none is given {got}")
        got = []
        for how in "up 10g", "up 5g", "down":
            sim.cmd(f"link {P} {how}")
            got.append(sim.speed(P))
        check(got == [4, 6, None], f"and the faster ones, which a 10G port has {got}")
        sim.cages()
        for r in SWITCH.items():
            sim.write(*r)
        sim.nic_capture()
        frame, got = MACS + bytes(50), []
        for p in range(9):
            sim.link(p, False)
            sim.send(frame, range(9))
            got.append([q for _, q, _ in sim.nic_read()])
            sim.link(p)
        sim.send(frame, range(9))
        got.append([q for _, q, _ in sim.nic_read()])
        check(got == [list(range(p)) for p in range(10)], f"every port has its own {got}")
        answers(sim, "the CPU's port, too", "link 9 up -> ok\nlink 9 down -> ok")


def registers(rtlsim):
    with Ctl(rtlsim) as sim:
        sim.write(0x5cb8, 0x12345678)
        sim.write(0x4e1c, 0x1001)
        for n in 4, 9, 2, 7, 1, 8:
            sim.sfr(*zip((0x93, 0x94, 0xa6, 0xa7, 0xa0), (n, 0x11 << 1 | 1, 0xab, 0xcb + n, 7)))		# a SerDes' registers
            sim.sfr(*zip((0xc2, 0xc3, 0xc4, 0xc5, 0xa6, 0xa7, 0xa0), (0xa4, 0x40 + n, 31 << 3, 1 << P, 0x12, 0x32 + n, 11)))	# a PHY's
        got = sim.ask("reg dump")[1:]
        check("r 5cb8 12345678" in got and "r 4e1c 00001001" in got and "s 1.11.0002 abcd" in got and f"p {P}.1f.a442 1234" in got
              and got == sorted(got, key=lambda l: ("rsp".index(l[0]), l)), f"reg dump: the switch's, the SerDes' and the PHYs' registers, each kind in order ({len(got)})")

        words = sim.read(0x5cb8), sim.phy(P, 31, 0xa442)
        answers(sim, "reg hold, phy hold and holds", f"""
            reg hold 5cb8 f -> ok
            reg hold 4e1c 80000000 -> ok
            phy hold {P} 31 a442 8001 -> ok
            phy hold 9 30 3F8 ffff -> ok""")
        got = sim.ask("holds"), sim.read(0x5cb8), sim.read(0x4e1c), sim.phy(P, 31, 0xa442), sim.phy(9, 30, 0x3f8), sim.phy(P + 1, 31, 0xa442)
        check(got[0] == ["ok 4", "r 4e1c 80000000", "r 5cb8 0000000f", f"p {P}.1f.a442 8001", "p 9.1e.03f8 ffff"] and got[1:5] == (0x1234567f, 0x80001001, 0x9235, 0xffff)
              and got[5] & 0x8001 != 0x8001, f"a held bit is set in what the firmware reads, there alone {got}")
        for q in ("reg release 5cb8", f"phy release {P} 31 a442"):
            sim.cmd(q)
        check((sim.read(0x5cb8), sim.phy(P, 31, 0xa442)) == words and sim.ask("holds") == ["ok 2", "r 4e1c 80000000", "p 9.1e.03f8 ffff"],
              "released, each reads as it was written, and the others are still held")
        for q in ("reg release all", "phy release all"):
            sim.cmd(q)
        check(sim.ask("holds") == ["ok 0"] and (sim.read(0x4e1c), sim.phy(9, 30, 0x3f8)) == (0x1001, 0), "and released all at once")

        sim.cmd("reg busy 5cac 1 3")
        sim.write(0x5cb8, 0x2000210)
        sim.write(0x5cac, 0x123 << 16 | 3 << 8 | 3)
        got = [(sim.read(0x5cac) & 1, len(sim.ask("table dump vlan")) - 1) for _ in range(5)]
        check(sim.ask("holds") == ["ok 1", "reg busy 5cac 1 3"] and got == [(1, 0)] * 3 + [(0, 1)] * 2,
              f"reg busy: a table's command is done at the fourth read {got}")
        sim.cmd("reg busy off")
        for vid in 4095, 0:
            sim.write(0x5cb8, 0x2000211)
            sim.write(0x5cac, vid << 16 | 3 << 8 | 3)
        got = sim.ask("table dump vlan"), sim.ask("holds")
        check(got == (["ok 3", "000 02000211", "123 02000210", "fff 02000211"], ["ok 0"]), f"off, at once; and table dump vlan has the three VLANs in order {got}")

        def counter(port, n):
            self = sim
            self.write(0xf60, n >> 3 << 8 | (n << 5 | port << 1 | 1) & 0xff)
            return self.read(0xf64) << 32 | self.read(0xf68)
        last = int(sim.ask("stat set 0 99 1").rsplit("-", 1)[1])
        for q in ("stat set 3 7 123456789aBcdef0", f"stat set 15 {last} ffffffffffffffff", "stat set 0 0 1"):
            sim.cmd(q)
        got = counter(3, 7), counter(15, last), counter(0, 0), counter(3, 6), counter(4, 7)
        check(got == (0x123456789abcdef0, 2 ** 64 - 1, 1, 0, 0), f"stat set: that port's counter, and no other {[hex(x) for x in got]}")


def flash_and_modules(rtlsim):
    with Ctl(rtlsim) as sim:
        image = open(os.path.join(sim.files, "program.bin"), "rb").read()
        size = 512 << 10
        got = bytes.fromhex(sim.cmd("flash read 0 65536")), sim.ask(f"flash read {size - 2:#x} 2"), sim.ask("flash read 0x102 3"), sim.ask(f"flash read {size} 0")
        check(got[0][:len(image)] == image and got[1:] == ("ok ffff", "ok 759850", "ok "), f"flash read: the image, up to 64 KiB at once, and up to the chip's end {got[1:]}")
        got = [sim.flash(6), sim.flash(4)]
        sim.cmd("flash wp on")
        got += [sim.flash(6), sim.ask("holds")]
        sim.flash(2, size - 4, b"\1\2")
        got += [sim.ask(f"flash read {size - 4} 2")]
        sim.cmd("flash wp off")
        got += [sim.flash(6), sim.ask("holds")]
        sim.flash(2, size - 4, b"\1\2")
        got += [sim.ask(f"flash read {size - 4} 2")]
        check(got == [2, 0, 0, ["ok 1", "flash wp"], "ok ffff", 2, ["ok 0"], "ok 0102"], f"flash wp: no write enable and no program while it is on {got}")

        got = []
        for at in 0x70000, 0x70fff:
            sim.flash(6)
            sim.flash(2, at, b"\0")
        for ms in 20, 200:			# this chip's 4 KB erase takes 30 ms
            sim.flash(6)
            got.append(sim.flash(0x20, 0x70000) & 1)
            sim.run(ms)
            sim.powercut()
            got += [sim.status() & 1, sim.ask("flash read 0x70000 1"), sim.ask("flash read 0x70fff 1")]
        check(got == [1, 0, "ok ff", "ok 00", 1, 0, "ok ff", "ok ff"], f"powercut in the middle of an erase: its first half is done, and it isn't busy any more {got}")

    path = os.path.join(Ctl.files, "flash")
    for first in True, False:
        with Ctl(rtlsim, "--flash", path) as sim:
            if first:
                sim.flash(6)
                sim.flash(2, size - 8, b"\5\6\7")
            got = sim.ask(f"flash read {size - 8} 4")
            with open(path, "rb") as f:
                kept = f.read()
        check(got == "ok 050607ff" and len(kept) == size and kept[:len(image)] == image and kept[-8:-4] == b"\5\6\7\xff",
              f"with --flash the file has it at once, and {'so it stays' if first else 'the next start goes on with it'} {got}")

    with Ctl(rtlsim) as sim:
        got = [sim.modules()]
        for q in (f"sfp 1 {bytes(range(256)).hex()}", f"sfp 2 {(bytes(255 - i for i in range(256)) + bytes(256)).hex()}", "sfp 1 empty", "sfp 2 empty"):
            sim.cmd(q)
            got.append(sim.modules())
        one, two = b"\3\4\5\6", b"\xfc\xfb\xfa\xf9"
        check([sorted(x.values()) for x in got] == [[], [one], [one, two], [two], []] and [*got[1]] != [*got[3]],
              f"sfp: each cage's EEPROM is on a bus of its own, of 256 or 512 bytes, until it is pulled {got}")


def flash_times(rtlsim):
    """To the µs: those of the chip's datasheet, if src/sys/flashctl.cpp has them, or else the ones in control.h"""
    for size, chip, want in (("512K", "a W25Q40CL", (15, 23, 30000, 150000)), ("2M", "a W25Q16JV", (11, 14, 45000, 150000)),
                             ("1M", "any other chip", (11, 14, 40000, 150000))):
        with Ctl(rtlsim, "--flash-size", size, image="idle.bin") as sim:
            busy = []
            for us, cmd, n in zip(want, (2, 2, 0x20, 0xd8), (1, 4, 0, 0)):
                for t in us - 1, us:
                    sim.flash(6)
                    busy.append(sim.flash(cmd, 0x10000, bytes(n), t / 1000) & 1)
                    sim.run(200)
            sim.sfr((0xb1, 5), (0x9e, 0x11), (0x80, 4))
            for _ in range(2):
                sim.run(0.001)
                busy.append(sim.peek("s:0x80", 1)[0] & 1)
        check(busy == [1, 0] * 5, f"{chip}: {want} µs for a program of one byte and of four, and an erase of 4 KB and of 64 KB, and 1 µs for a command {busy}")


def restarts(rtlsim):
    module = bytes(range(256)).hex()
    with Ctl(rtlsim) as sim:
        for q in (f"link {P} up 100m", f"sfp 1 {module}", "reg hold 4e1c 70000000", f"phy hold {P} 31 a442 8", "flash wp on", "reg busy 5cac 1 2"):
            sim.cmd(q)
        held = ["ok 4", "r 4e1c 70000000", f"p {P}.1f.a442 0008", "flash wp", "reg busy 5cac 1 2"]
        buses, seen = sim.modules(), []
        for how, again in (sim.powercut, "powercut"), (sim.reset, "reset"):
            sim.poke("total", b"\x11\x22")
            sim.poke("s:0x8d", b"\x5a")
            sim.cmd("stat set 1 1 5")
            sim.uart_read()
            sim.uart_write("ab")
            sim.run(0.5)
            t, cycles = sim.time()[1], sim.time()[0]
            total = int.from_bytes(sim.peek("total", 2), "little")
            at = how()
            after = sim.time()
            sim.uart_write("c")
            sim.run(0.5)
            now = int.from_bytes(sim.peek("total", 2), "little")
            lines, busy = [x[1:] for x in sim.uart_read()], []
            sim.write(0x5cac, 1 << 16 | 3 << 8 | 3)
            while len(busy) < 4:
                busy.append(sim.read(0x5cac) & 1)
            for r in SWITCH.items():
                sim.write(*r)
            sim.nic_capture()
            sim.send(MACS + bytes(50), [P, Q])
            out = [p for _, p, _ in sim.nic_read()]
            seen.append((at == after[1] == t and after[0] == cycles, total, now, sim.peek("s:0x8d", 1)[0], lines, sim.ask("holds") == held, sim.modules() == buses,
                         sim.speed(P), sim.read(0x4e1c) >> 28, sim.phy(P, 31, 0xa442) & 8, sim.flash(6), busy, out))
        check([s[3:] for s in seen] == [(0, [("ab", False), ("c", False)], True, True, 1, 7, 8, 0, [1, 1, 0, 0], [P])] * 2,
              f"powercut and reset: the program starts anew, and the line it was at ends there; links, modules and what is held stay {[s[3:] for s in seen]}")
        check([s[:3] for s in seen] == [(True, 0x2213, 1), (True, 0x2213, 0x2214)],
              f"time goes on from where it was; its memory is a new one's after a power cut, and the same after a reset {[s[:3] for s in seen]}")
        for q in (f"link {P} down", "sfp 1 empty", "reg release all", "phy release all", "flash wp off", "reg busy off", "powercut"):
            sim.cmd(q)
        check((sim.speed(P), sim.modules(), sim.ask("holds")) == (None, {}, ["ok 0"]), "what was taken back stays so")
        sim.uart_write("lost")
        sim.powercut()
        sim.run(1)
        check(sim.uart_read() == [] and sim.ask("nic stats").startswith("ok rx 0 dropped 0 "), "what is still on the wire is lost, and the NIC's counts begin anew")

    got = []
    for cuts in 0, 1, 2:
        sim = Ctl(rtlsim)
        for _ in range(max(1, cuts)):
            sim.flash(6)
            sim.flash(0x20, 0x70000)
            sim.uart_write("B")
            sim.run(1)
            if cuts:
                sim.powercut()
                sim.run(1)
        found = [x for x in sim.checks() if x[1] != "unmodelled"]
        sim.close()
        got.append((sim.p.returncode, [x[1] for x in found], all(x[2].endswith(f", t={x[0] / 1000:.3f} ms") for x in found)))
    check(got == [(6, ["flash-busy"] * n, True) for n in (1, 1, 2)],
          f"a program that reads its bank while the flash is busy: checks has it and when it was, and rtlsim ends with 6, also after a power cut or two {got}")


def ran(path):
    """The addresses below 0x2000 whose instructions ran (src/sys/coverage.h), and how many there are in all"""
    d = open(path, "rb").read()
    assert d[:8] == b"RTLCOV1\n" and (len(d) - 8) % 8196 == 0
    parts = {(d[at], d[at + 1]): d[at + 4:at + 8196] for at in range(8, len(d), 8196)}
    common = parts.get((0, 0), b"")
    return {a for a in range(8 * len(common)) if common[a >> 3] >> (a & 7) & 1}, sum(b.bit_count() for p in parts.values() for b in p)


def own_reset(rtlsim):
    sim = Ctl(rtlsim, "--trace-reset", stderr=subprocess.PIPE)
    sim.uart_write("1\n2\nabR")			# it sends the R back, too, and resets the chip
    sim.run(1)
    sim.uart_write("cd\n")
    sim.run(1)
    got = [x[1:] for x in sim.uart_read()]
    sim.close()
    said = sim.p.stderr.read().decode()
    sim.p.stderr.close()
    check(got == [("1", True), ("2", True), ("abR", False), ("cd", True)], f"the firmware's own chip reset ends the line it was at, as the request does {got}")
    check(re.fullmatch(r"rtlsim: chip reset 1 at pc 0x01[0-9a-f]{2}, after 2 UART lines, before setup_clock\(\)\n", said), f"and --trace-reset says after how many {said!r}")


def files_of_the_command_line(rtlsim):
    d = Ctl.files
    image, other = bytes(range(256)), bytes(256)
    paths = [os.path.join(d, n) for n in ("module", "secreg")]

    def security(sim):
        """The first bytes of the flash's security registers, by its read command"""
        sim.sfr((0xb1, 0x48), (0x9e, 4), (0xab, 0), (0xaa, 0), (0xa9, 0), (0x80, 4))
        sim.run(0.02)
        return b"".join(sim.peek(f"s:{s:#x}", 1) for s in range(0xac, 0xb0))

    def put(what):
        for p in paths:
            with open(p, "wb") as f:
                f.write(what)
    for what, change in (("gone", lambda: [os.unlink(p) for p in paths]), ("too short", lambda: put(b"x")), ("others", lambda: put(other))):
        put(image)
        said = ""
        sim = Ctl(rtlsim, "--sfp", "1=" + paths[0], "--flash-secreg", paths[1], stderr=subprocess.PIPE)
        before = sim.modules(), security(sim)
        change()
        try:
            sim.powercut()
            sim.run(1)
            after = sim.modules(), security(sim)
        except SimError as e:
            after = str(e)
        sim.close()
        said = sim.p.stderr.read().decode()
        sim.p.stderr.close()
        check([*before[0].values()] == [image[3:7]] and before[1] == image[:4] and after == before,
              f"a power cut when a module's file and the security registers' are {what}: it goes on with what they held at the start {(after, said)}")
    put(image)
    with open(paths[0], "wb") as f:
        f.write(image[:255])
    for what, args, want in (("no such module file", ["--sfp", "1=" + paths[0] + "s"], f"cannot read {paths[0]}s"),
                             ("one of 255 bytes", ["--sfp", "1=" + paths[0]], f"{paths[0]}: an SFP EEPROM is 256 or 512 bytes"),
                             ("one for a cage that isn't there", ["--sfp", "3=" + paths[1]], "the swgt024_v2_0_unmanaged board has no SFP slot 3"),
                             ("no such file of security registers", ["--flash-secreg", paths[1] + "s"], f"cannot read {paths[1]}s")):
        p = subprocess.run([rtlsim, "--control", os.path.join(d, "ctl"), "--image", os.path.join(d, "program.bin"), "--board", BOARD, *args],
                           stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30)
        check((p.returncode, p.stderr.decode()) == (1, f"rtlsim: {want}\n"), f"{what}: rtlsim says so and doesn't start {p.stderr.decode()!r}")


def coverage_and_banks(rtlsim):
    with Ctl(rtlsim, "--check-banks", os.path.join(Ctl.files, "program.map")) as sim:
        path = os.path.join(sim.files, "cov")
        sim.run(1)
        sim.cov_dump(path)
        got = [ran(path)]
        clean = sim.checks()
        sim.uart_write("B")
        sim.run(1)
        sim.cov_dump(path)
        got.append(ran(path))
        sim.powercut()
        sim.cov_dump(path)
        got.append(ran(path))
        sim.cov_reset()
        sim.cov_dump(path)
        got.append(ran(path))
        check(got[0][0] == {0, 0x100, 0x103} and got[0][1] == 3 and {0x106, 0x123, 0x129} < got[1][0] and got[1][1] == len(got[1][0]) + 1
              and got[2] == got[1] and got[3] == (set(), 0), f"cov dump: what ran, a bank's too, over a power cut; cov reset: nothing {[n for _, n in got]}")
        dirty = sim.checks()
        check([x[1:] for x in clean] == [("bank", "bank check: clean (0 banked constant reads, 4 listed bytes)")], f"checks with --check-banks: nothing wrong at first {clean}")
        check(len(dirty) == 4 and all(x[1] == "bank" for x in dirty) and "00:012d" in dirty[1][2] and "reads code as data" in dirty[3][2],
              f"and then a constant that is code, a line of the report each {dirty}")


NO_SUCH = """run | run 1 2 | sym | sym a b | peek | peek total | peek total 1 2 | poke | poke total | poke total 00 00 | uart | uart read x | uart erase | nic
    | nic inject | nic inject 4 | nic inject 4 00 00 | nic stats x | nic erase | nic capture | nic capture maybe | nic capture read x | link | link 4 | link 4 sideways
    | link 4 up 1g 1g | checks x | cov | cov reset x | cov dump | cov dump a b | cov erase | reg | reg dump x | reg erase 5cac | reg hold 5cac | reg hold 5cac 1 1
    | reg release | reg busy 5cac 1 | reg busy on | reg busy off x | table | table dump | table dump acl | table dump l2 x | table erase l2 | flash | flash read
    | flash read 0 | flash wp | flash wp maybe | holds x | phy | phy hold 3 31 a434 | phy hold 3 31 a434 1 1 | phy release | stat | stat set 1 1 | stat get 1 1
    | stat set 1 1 1 1 | sfp | sfp 1 | sfp 1 empty x | reset x | powercut x | quit x | time x | TIME | hello"""


def wrong_ones(rtlsim):
    with Ctl(rtlsim) as sim:
        for r in SWITCH.items():
            sim.write(*r)
        sim.link(P)
        sim.cmd("reg hold 4e1c 1")
        sim.uart_write("abc")
        sim.run(1)
        before = sim.state()
        lines = [" ".join(l.split()) for l in NO_SUCH.split("|")]
        answers(sim, "no such request", "\n".join(f"{l} -> err unknown request: {l}" for l in lines))
        answers(sim, "running", r"""
            run x -> err bad time (ms, up to three decimals): x
            run -1 -> err bad time (ms, up to three decimals): -1
            run 1.2345 -> err bad time (ms, up to three decimals): 1.2345
            run 1.x -> err bad time (ms, up to three decimals): 1.x
            run .5 -> err bad time (ms, up to three decimals): .5
            run until -> err run until pc=<loc> | uart=/<re>/ | <loc> <op> <value>
            run until pc= -> err no symbol ...
            run until pc=nosuch -> err no symbol nosuch
            run until pc=total -> err pc= takes a code address
            run until pc=x:0x100 -> err pc= takes a code address
            run until pc=got max -> err expected: max <ms>
            run until pc=got max 1 2 -> err expected: max <ms>
            run until pc=got max x -> err bad time (ms, up to three decimals): x
            run until pc=got min 1 -> err expected: max <ms>
            run until uart=/abc -> err uart=/<re>/: no closing /
            run until uart=/abc\/ -> err uart=/<re>/: no closing /
            run until uart=/abcd/ max -> err expected: max <ms>
            run until uart=/abcd/ 5 -> err expected: max <ms>
            run until uart=/abcd/ max x -> err bad time (ms, up to three decimals): x
            run until uart=/(/ -> err regex: ...
            run until uart=/[/ max 1 -> err regex: ...
            run until total -> err run until <loc> <op> <value> [max <ms>]
            run until total == -> err run until <loc> <op> <value> [max <ms>]
            run until total = 9 -> err op: == != < > &
            run until total == x -> err bad number: x
            run until total == 9 max -> err expected: max <ms>
            run until total == 9 min 1 -> err expected: max <ms>
            run until total/3 == 9 -> err width: 1, 2 or 4
            run until total/x == 9 -> err bad number: x
            run until total/ == 9 -> err bad number: ...
            run until nosuch == 9 -> err no symbol nosuch""")
        got = sim.ask("run until uart=/(/")
        check(re.fullmatch(r"err regex: [A-Z][ -~]{9,}", got), f"and what is wrong with the regex: {got}")
        answers(sim, "memory", """
            sym nosuch -> err no symbol nosuch
            peek nosuch 1 -> err no symbol nosuch
            peek x:nosuch 1 -> err no symbol nosuch
            peek x: 1 -> err no symbol ...
            peek flag 1 -> err flag is a bit
            peek q:0 1 -> err bad space q (x i s c b<n>)
            peek b:0x4000 1 -> err bad space b (x i s c b<n>)
            peek bx:0x4000 1 -> err bad number: x
            peek x:0x1g 1 -> err bad number: 0x1g
            peek total x -> err bad number: x
            peek x:0 65537 -> err too long
            poke total 5 -> err bad hex: 5
            poke total zz -> err bad hex: zz
            poke total 0x05 -> err bad hex: 0x05
            poke wait 00 -> err poke: x, i or s
            poke c:0x100 00 -> err poke: x, i or s
            poke b1:0x4000 00 -> err poke: x, i or s
            uart write hex:1 -> err bad hex: 1
            uart write hex:zz -> err bad hex: zz""")
        answers(sim, "frames and links", """
            nic inject x 00 -> err bad number: x
            nic inject 10 00 -> err port: 0-9
            nic inject 4 0 -> err bad hex: 0
            nic inject 4 zz -> err bad hex: zz
            link x up -> err bad number: x
            link 10 up -> err port: 0-9
            link 10 down -> err port: 0-9
            link 4 up 3g -> err bad speed (10m 100m 1g 2g5 5g 10g...""")
        answers(sim, "registers, counters, flash, modules and coverage", """
            reg hold zz 1 -> err bad number: ...
            reg hold 5cac zz -> err bad number: ...
            reg release zz -> err bad number: ...
            reg busy 5cad 1 3 -> err reg busy: only 5cac 1 (TBL_CTRL execute)
            reg busy 5cac 2 3 -> err reg busy: only 5cac 1 (TBL_CTRL execute)
            reg busy 5cac 1 x -> err bad number: x
            phy hold x 31 a434 1 -> err bad number: x
            phy hold 3 x a434 1 -> err bad number: x
            phy hold 3 31 zz 1 -> err bad number: ...
            phy hold 3 31 a434 zz -> err bad number: ...
            phy release 3 -> err phy release <phy> <dev> <reg> | all
            phy release 3 31 -> err phy release <phy> <dev> <reg> | all
            phy release all 1 -> err phy release <phy> <dev> <reg> | all
            phy release 3 31 zz -> err bad number: ...
            stat set 16 0 1 -> err stat set: port 0-15, counter 0-...
            stat set 0 64 1 -> err stat set: port 0-15, counter 0-...
            stat set x 0 1 -> err bad number: x
            stat set 0 x 1 -> err bad number: x
            stat set 0 0 zz -> err bad number: ...
            flash read x 4 -> err bad number: x
            flash read 0 x -> err bad number: x
            flash read 0 65537 -> err too long
            sfp 0 empty -> err no SFP slot 0 on this board
            sfp 3 empty -> err no SFP slot 3 on this board
            sfp x empty -> err bad number: x
            sfp 1 00 -> err an SFP EEPROM is 256 or 512 bytes
            sfp 1 zz -> err bad hex: zz
            cov dump /nonexistent/x -> err cannot write /nonexistent/x""")
        answers(sim, "numbers that are too large, by little or by much, or have a sign, or something behind them", """
            run 147573952589677 -> err too large: 147573952589677
            run 99999999999999999999 -> err too large: 99999999999999999999
            run until pc=got max 147573952589677 -> err too large: 147573952589677
            run until total == 3 max 1000000000000 -> err too large: 1000000000000
            run until total == 0x10000 max 1 -> err too large: 0x10000
            run until total/1 == 256 max 1 -> err too large: 256
            run until four == 0x100000000 max 1 -> err too large: 0x100000000
            run until total == -1 max 1 -> err bad number: -1
            run until total/0 == 9 max 1 -> err width: 1, 2 or 4
            run until total/8 == 9 max 1 -> err width: 1, 2 or 4
            run until total/4294967298 == 9 max 1 -> err width: 1, 2 or 4
            peek total 4294967297 -> err too long
            peek total +1 -> err bad number: +1
            peek b256:0x4000 1 -> err too large: 256
            nic inject 4294967300 00 -> err port: 0-9
            link 4294967300 down -> err port: 0-9
            link -1 up -> err bad number: -1
            link 4 down 1g -> err unknown request: link 4 down 1g
            reg hold 10000 1 -> err too large: 10000
            reg hold 5cac 100000000 -> err too large: 100000000
            reg hold -5cac 1 -> err bad number: -5cac
            reg release 10000 -> err too large: 10000
            reg release 14e1c -> err too large: 14e1c
            reg busy 10000 1 3 -> err too large: 10000
            reg busy 15cac 1 3 -> err too large: 15cac
            reg busy 5cac 100000000 3 -> err too large: 100000000
            reg busy 5cac 100000001 3 -> err too large: 100000001
            reg busy 5cac 1 4294967296 -> err too large: 4294967296
            reg busy 5cac 1 -1 -> err bad number: -1
            phy hold 256 31 a434 1 -> err too large: 256
            phy hold 4 32 a434 1 -> err too large: 32
            phy hold 4 31 10000 1 -> err too large: 10000
            phy hold 4 31 a434 10000 -> err too large: 10000
            phy release 4 31 1a434 -> err too large: 1a434
            stat set 1 1 ffffffffffffffff0 -> err too large: ffffffffffffffff0
            stat set 4294967297 1 5 -> err stat set: port 0-15, counter 0-...
            stat set 1 4294967297 5 -> err stat set: port 0-15, counter 0-...
            stat set 1 1 12zz -> err bad number: 12zz
            stat set 1 1 -1 -> err bad number: -1
            stat set 1 1 10000000000000000 -> err too large: 10000000000000000
            flash read 0 4294967297 -> err too long
            flash read -1 1 -> err bad number: -1
            sfp 4294967296 empty -> err too large: 4294967296
            sfp 4294967297 empty -> err too large: 4294967297
            sfp 257 empty -> err no SFP slot 257 on this board
            sfp -1 empty -> err bad number: -1""")
        answers(sim, "what begins or ends outside its space", """
            peek x:0xffff 2 -> err x is 0x0-0xffff
            peek x:0x10000 1 -> err too large: 0x10000
            peek i:0xff 2 -> err i is 0x0-0xff
            peek i:0x100 1 -> err i is 0x0-0xff
            peek i:total 1 -> err i is 0x0-0xff
            peek s:0x7f 1 -> err s is 0x80-0xff
            peek s:0xff 2 -> err s is 0x80-0xff
            peek c:0xffff 2 -> err c is 0x0-0xffff
            peek b1:0xfffe 3 -> err b is 0x0-0xffff
            poke x:0xfffe 010203 -> err x is 0x0-0xffff
            poke i:0xff 0102 -> err i is 0x0-0xff
            poke s:0x7f 01 -> err s is 0x80-0xff
            poke s:0xf1 010203040506070809101112131415161718 -> err s is 0x80-0xff
            run until x:0xffff/2 == 1 max 1 -> err x is 0x0-0xffff
            flash read 0x7ffff 2 -> err the flash is 0x0-0x7ffff
            flash read 0x80000 1 -> err the flash is 0x0-0x7ffff
            flash read 0x100000000 1 -> err the flash is 0x0-0x7ffff""")
        answers(sim, "the largest that there are", """
            run until total == 3 max 999999999999.999 -> ok hit 1.000
            run until total/1 == 0xff max 0 -> ok timeout 1.000
            run until total == 65535 max 0 -> ok timeout 1.000
            run until four == 0xffffffff max 0 -> ok timeout 1.000""")
        sim.s.sendall(b"\n")
        check(sim._line() == "err empty request", "an empty line: that it is")
        after = sim.state()
        check(after == before, f"after all of them everything is as it was {[a[:60] for a, b in zip(after, before) if a != b]}")
        check(sim.uart_text() == "abc" and sim.speed(P) == 2 and sim.ask("run 1") == "ok 2.000", "and rtlsim goes on")
    with Sim(os.path.join(Ctl.files, "program.bin"), rtlsim=rtlsim, args=["--quiet"]) as sim:
        try:
            got = sim.peek("total", 1)
        except SimError as e:
            got = str(e)
        check(got == "'peek total 1': err no symbol total (no --map)", f"a name without a map: {got}")


def talking(rtlsim):
    """The wire itself, and how rtlsim starts and ends"""
    d = Ctl.files
    image, path = os.path.join(d, "program.bin"), os.path.join(d, "ctl")

    def start(*args, path=path):
        p = subprocess.Popen([rtlsim, "--control", path, "--image", image, *args], stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)
        while not os.path.exists(path) and p.poll() is None:
            time.sleep(0.01)
        return p

    def talk(*parts, end=True):
        """What comes back for these, and the exit code"""
        p = start()
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(path)
            for x in parts:
                s.sendall(x)
                time.sleep(0.05)
            if end:
                s.shutdown(socket.SHUT_WR)
            got = b""
            while x := s.recv(4096):
                got += x
        p.stderr.close()
        return got.decode().split("\n")[:-1], p.wait(30), os.path.exists(path)
    got = talk(b"run 1\ntime\r\nrun 1\nti", b"me\n")
    check([x.split()[-1] for x in got[0]] == ["1.000", "1.000", "2.000", "2.000"] and got[1] == 0,
          f"several requests at once, a CR, and one in two parts; the client goes, and rtlsim ends with 0 {got[:2]}")
    got = talk(b"uart write a\r\nrun 1\r\npeek 0x30 1\r\npeek i:0x30 1\r\n")[0]
    check(got == ["ok", "ok 1.000", "ok 00", "ok 01"], f"the CR isn't part of what is written {got}")
    got = talk(b"time\nquit\ntime\n", end=False)
    check(got == (["ok 0 0.000", "ok"], 0, False), f"quit: ok, and the end, with 0, and the socket is gone {got}")

    for what, args, where, want in (("a map that isn't there", ["--map", os.path.join(d, "none")], path, "cannot read " + os.path.join(d, "none")),
                                    ("a path too long for a socket", [], "/" + "x" * 107, "control socket path too long"),
                                    ("one in a folder that isn't there", [], os.path.join(d, "none/ctl"), f"cannot listen on {d}/none/ctl: No such file or directory"),
                                    ("with --nic", ["--nic", path + "2", "--nic-port", "4"], path, "--control takes no --nic, --ofp, --cable or --powercut-after"),
                                    ("with --ofp", ["--ofp", path + "2"], path, "--control takes no --nic, --ofp, --cable or --powercut-after"),
                                    ("with --cable", ["--cable", f"4={path}2,{path}3"], path, "--control takes no --nic, --ofp, --cable or --powercut-after"),
                                    ("with --powercut-after", ["--powercut-after", "1"], path, "--control takes no --nic, --ofp, --cable or --powercut-after")):
        p = start(*args, path=where)
        said = p.communicate(timeout=30)[1].decode()
        check(p.returncode == 1 and said == f"rtlsim: {want}\n", f"{what}: rtlsim says so and ends with {p.returncode} {said!r}")


def described(rtlsim):
    """control.h against what was asked, and against control.cpp"""
    src = os.path.join(HERE, "../../src/ctl/control.")
    forms = [f for l in re.findall(r"^//   (\S.*)", open(src + "h").read(), re.M) for f in re.split(r" \| (?=sfp|reg)", re.split(r"  +", l)[0])]
    known = set(re.findall(r'\bc == "(\w+)"', open(src + "cpp").read()))
    check({f.split()[0] for f in forms} == known, f"control.h describes the requests that control.cpp knows: {len(forms)} forms of {len(known)}")
    missing = []
    for f in forms:
        begins = re.split(r" ?[<\[|]| (?:on|up|vlan)\b", f)[0]
        replies = {err for line, err in asked.items() if line.startswith(begins)}
        if replies != {False, True}:
            missing.append(f"{begins}: {replies}")
    check(not missing, f"each was asked here, right and wrong {missing or ''}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-ctl-") as d:
        Ctl.files = d
        code = bytearray(0x4000 - 2) + BANKED
        code[0:3], code[0x100:0x100 + len(PROGRAM)] = b"\x02\x01\x00", PROGRAM
        for name, what in (("program.bin", b"\x00\x40" + code), ("loop.bin", b"\x00\x40" + LOOP), ("idle.bin", b"\x00\x40" + IDLE), ("program.map", MAP.replace("\n", "\r\n").encode()),
                           ("program.rst", LISTING.encode())):
            with open(os.path.join(d, name), "wb") as f:
                f.write(what)
        for test in (running, cut_up, memory, uart, frames, learned, links, registers, flash_and_modules, flash_times, restarts, own_reset, files_of_the_command_line,
                     coverage_and_banks, wrong_ones, talking, described):
            test(a.rtlsim)
    print("test_every_request: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
