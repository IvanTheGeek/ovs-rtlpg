# rtlsim

> This is `main-itg`, IvanTheGeek's version: sirmick's `main` with the changes that [CHANGES.md](CHANGES.md) lists, under
> the same [MIT license](LICENSE). This fork's `main` is sirmick's, unchanged.

An RTL837x Ethernet switch, simulated by running the real, unmodified
RTLPlayground firmware on an emulated 8051 and reproducing the switch chip
around it. The firmware boots to its CLI, serves its web UI, installs firmware
updates, and switches traffic; the front ports are Open vSwitch ports, so the
whole thing behaves as a real managed switch with an IP. See
[DESIGN.md](DESIGN.md) for how it is built.

## What is modelled

- The 8051 (MAME's mcs51/DW8051 core) with the RTL837x's code banking.
- The flash chip (SPI-NOR), so the saved config and firmware updates persist.
- The switch core: the register handshake, SerDes, SMI/PHY, and the VLAN / L2 /
  counter tables. The counters have each port's frames and bytes, but not which
  frames were multicast or how long they were (`src/sys/tables.h`). A port that
  the firmware switches off has no link, and neither has what is on it. The port
  of an SFP cage has one only with a module in the cage that the firmware has set
  the port up for, and at the speed that the cable's other end has. What is behind
  a copper module keeps its link when the port loses it, and so does what is on a
  port whose MAC the firmware forces down.
- The CPU-port NIC, the I2C master and SFP modules, and (on PoE boards) an
  RTL8238B PoE-controller stub.
- The fabric: a compiler from the chip's register state to an OpenFlow flow
  set, so OVS forwards exactly as the firmware configured the chip — VLANs,
  PVIDs, accepted frame types, the ingress filter, isolation, L2 learning and
  ageing, STP's port states, link aggregation, rate limits and storm control,
  port mirroring, and what the chip keeps for its CPU or drops (IGMP, BPDUs,
  LACP, LLDP).

Not modelled: analog PHY/SerDes behaviour, line-rate throughput or latency,
and the boot ROM. A chip reset reloads the code,
restarts the CPU and puts the switch back to its start: a setting that wasn't
saved is gone, a copper port's speed included. On a board with a second chip,
an RTL8224, its four ports have a reset of their own, by a pin, if the board
file names it (`DESIGN.md`). Why some resets hang real hardware is not known;
under `--control` (or with `--early-reset-hang`) a reset made by the application
before its switch init hangs the chip until a power cut, as the 8x's did on
the bench, with the end of RTLPlayground's switch init as a proxy trigger
(`sys/system.h`; a reset by the loader boots; `--no-early-reset-hang` turns
it off). Nothing hangs without `--switch-init REG:MASK`, the register write
that ends the switch init: RTLPlayground's is `632c:1f0000`.
Registers nobody has modelled are plain storage, and the first access to each
is logged (`unmodelled reg ...`).
[doc/what-is-modelled.md](doc/what-is-modelled.md) has every part, with how
sure it is: measured on a switch, taken from the firmware, or assumed.

## Build and run

On Debian 13, this is all that the simulator and its tools need. The second line
is for a network (below) alone:

    sudo apt install git make g++ python3
    sudo apt install python3-yaml iproute2 iputils-ping ethtool openvswitch-switch

Then:

    make -j                 # build/rtlsim
    make test -j            # ISA, banking and firmware-boot tests (needs SDCC)

Boot a firmware image and type at its CLI, until `^C`:

    build/rtlsim --quiet --cycles 0 --image fw.bin

Without `--cycles 0` it ends after 100 million machine cycles, about three
seconds of the firmware's time, before its prompt. A script can send
it commands. RTLPlayground's own firmware and one with the object model have
different ones:

    tools/simconsole.py fw.bin --cmd "port 1 show" --cmd l2
    tools/simconsole.py fw.bin --cmd "get port.1" --cmd "get state.l2"

`fw.bin` is a full flash image (512 KiB / 1 / 2 MiB), the kind RTLPlayground's
build produces. `--flash state.bin` keeps the chip in a file across runs, so
the saved config, firmware updates and loader state persist. `--board FILE`
selects the hardware (below); without it, the built-in SWTG024AS is used. The
web password is 1234 and the default address, from the image's config, is
192.168.10.247 in RTLPlayground's (CLI: `ip`).

Tests need SDCC to build their 8051 programs; by default the one in
`$RTLPG/toolchain` (`RTLPG` defaults to `~/src/RTLPlayground`).

## On a network

The simplest wiring puts one front port on a UNIX socket:

    build/rtlsim --image fw.bin --cycles 0 --nic /tmp/sw.sock --nic-port 4

`--nic PATH --nic-port N` wires physical port N (4 is front port 1 on the
SWTG024AS) straight to the CPU, over a UNIX stream socket framed as QEMU's
`-netdev stream`. The peer is QEMU, or rtlpg-tests' `net/tapbridge.py` onto a tap.
While a peer is connected the firmware's clock is held to the wall clock, so
protocol timers agree with the peer (`--no-realtime` turns that off).

Both this socket and control mode's `nic inject` bypass the OVS flow
tables, and go by the same rules (`src/sys/intake.h`): whether the port takes
a frame in, by its STP state, its accepted frame types and its VLANs, whether
the CPU gets it, by the traps, the isolation and the L2 table, and whether the
switch learns its sender. What neither has is a way to another front port. To
test isolation, send traffic between front ports over OVS and check delivery
on both allowed and blocked paths.

For the full switch, rtlsim is the OpenFlow controller of an OVS bridge:

    tools/rtlswitch.py fw.bin --host 1=192.168.10.1/24 --host 2=192.168.10.3/24
    sudo ip netns exec rtl-sw0-1 ping 192.168.10.247

`tools/rtlswitch.py` needs sudo, at its end too, and can't ask for a password:
if yours asks for one, start the tool itself with `sudo`. It builds a private
OVS, makes every front port
an OVS port, and gives each `--host FRONT=ADDR/LEN` its own network namespace
(`rtl-sw0-FRONT`) with Linux on that port. `--port FRONT=IFACE` puts a real
interface there instead; `eth0` is refused. `--flash FILE` keeps the switch's
flash, and `tools/flashcfg.py FILE --set "ip 10.0.0.2" ...` edits that saved
config while the switch is off. The serial console is the terminal; `^C`
removes everything. Nothing outside these namespaces is touched.

Several switches, cabled to each other:

    tools/rtlswitch.py fw.bin --topo topo.yaml

`--topo FILE` runs the switches in a YAML topology (see "Topology file" in
DESIGN.md; the format is documented in `tools/rtlswitch.py`), each on its own
namespace and OVS, with a veth pair for every cable between front ports and
Linux hosts on the ports they name. The consoles share the terminal, each line
behind its switch's name; `NAME CMD` goes to one switch's CLI, and
`link a.4 down|up` pulls or replugs a cable, which both firmwares see. The two
switches on a cable tell each other what their ports offer (`--cable`), so they
link as real ones do: copper ports at 2.5G, and at 100M at both ends once one of
them is set to that.

The Open vSwitch is the system's, such as Debian's package `openvswitch-switch`.
`OVS_PREFIX` names the folder of another one, a newer version or one with a fix:

    ./boot.sh && ./configure --prefix=/opt/ovs && make && sudo make install   # in its source
    OVS_PREFIX=/opt/ovs tools/rtlswitch.py fw.bin --host 1=192.168.10.1/24

[IvanTheGeek/ovs](https://github.com/IvanTheGeek/ovs/tree/main-itg) is such a
one: Open vSwitch with fixes for the faults that we found in it with rtlsim,
on its branch `main-itg`. Its `CHANGES.md` has them. Our tests run on it, and
rtlsim works with a distribution's as well.

## As a VM

    make vm                 # build/vm/rtlsw.qcow2 (Alpine, ~60 MB)
    make -C ../rtlpg-tests vm       # boot it under QEMU, no root (~15 s; rtlpg-tests)

`make vm` builds a small VM that boots into the switch: rtlsim running the
firmware as the controller of a kernel-datapath OVS bridge over the VM's NICs.
NIC *n* is front port *n*+1; the second serial port is the firmware's CLI;
`-fw_cfg opt/rtlsw/conf` sets the firmware, board and SFP modules; and a data
disk labelled `RTLSW` keeps the flash across boots. See
[tools/vm/README.md](tools/vm/README.md) for the full QEMU command line. This
is the self-contained artifact: no host OVS, namespaces or privileges.

## Board files

The firmware carries its own port map and pin assignments; the board file
describes what is actually on the board, so a wrong one misbehaves as it would
on silicon. `--board FILE` (`src/sys/board.h`) gives the chip type, revision,
UUID and lot number (which set the default MAC and the loop-detection ID), the
flash chip, the front ports, and the SFP cages (slot, detect/LOS pins, I2C
pins) and their modules. Each switch on one network needs a UUID of its own,
different in more than the sixth digit: that one becomes the MAC's last, where
the firmware's BPDUs have a port's number.
`tools/mkboard.py` drafts a file from RTLPlayground's machine sources;
`boards/` has a draft for each of its machines. The flash size isn't in those
sources; it comes from RTLPlayground's pages of devices, and a file says so if
they don't have it and 2 MB is assumed (`--flash` sets another). The built-in
default is the SWTG024AS (`boards/swgt024_v2_0_unmanaged.json`).

`--sfp SLOT=EEPROM.bin` inserts a module in cage 1 or 2: its detect pin goes low
and its EEPROM (SFF-8472 A0h, plus A2h diagnostics if the file is 512 bytes)
answers on the cage's I2C bus. `tools/mksfp.py` writes one
(`--speed 10g|2g5|1g|100m`, `--vendor`, `--model`, and `--copper` for one with a
PHY and an RJ45 socket); give the cage's port a cable too (`--link 8=up` for
slot 1). It has its link once the firmware has read the module and set the
chip's SerDes for that port to the module's speed (register 0x7b20), some time
after the prompt. With an empty cage it never has one, nor with a firmware that
leaves the SerDes off, as both are out of reset, or sets it to another speed
than the cable's other end has; and then what is there has none either. The
other end has the speed that the module is made for, unless `--link` gives it
another: with `--link 8=1g` and a 10G module there is a link once the firmware
is told to set the port to 1G. Two simulated switches on one cable go by each
other instead (`--cable`): with 10G modules, they link at 1G once both are set to
that. With a copper module the port links at the module's speed, whatever
`--link` says.

## Options

    build/rtlsim --image fw.bin [options]

| Option | |
|---|---|
| `--flash FILE` | keep the chip in a file across runs |
| `--flash-size 512K` | flash size (else from the board, else 512K) |
| `--board FILE` | the board (above) |
| `--image FW` | initial flash contents (or the whole of it, in memory) |
| `--cycles N` | run N machine cycles, or `0` for no limit |
| `--realtime`, `--no-realtime` | hold the firmware's clock to the wall clock while a peer is connected, or don't (on with `--nic` and `--ofp`) |
| `--link P=SPEED` | plug a cable into physical port P, whose other end does up to SPEED (`10m` `100m` `1g` `2g5` `5g` `10g`; `10m-half` `100m-half` only half duplex; `up` if that doesn't matter; `down`). A copper port links at the best that both ends offer, and the firmware sets what the port does; an SFP cage's links with a module in it (`--sfp`) that the firmware has set up, and at SPEED alone, or with `up` at the module's |
| `--cable P=HERE,THERE` | the cable in physical port P goes to a port of another rtlsim, or to another one of this. Its two ends tell each other what they offer: this one has a socket at HERE, the other one at THERE, and there the option has the two paths the other way round. `--link`'s speed counts until that end has said something. Whether the cable is in still comes from `--link` or Open vSwitch |
| `--nic PATH --nic-port N` | wire physical port N to the CPU over a socket |
| `--nic-rx-ring BYTES` | how much the CPU port's receive ring holds (`--control`: 10240; else what the firmware programs) |
| `--ofp PATH` | act as the OpenFlow controller of an OVS bridge on PATH |
| `--ageing S` | how long a learned address stays, 0-65535 seconds (300) |
| `--stale-flush N` | every Nth time that the firmware has the chip forget a port's addresses, it forgets those of the ports that its register had before, as an RTL8372 now and then does. A firmware that writes the ports first and then the go doesn't notice (never) |
| `--sfp SLOT=FILE` | a module in an SFP cage, whose port has no link without one |
| `--rtl8238b-e8 N`, `--rtl8238b-alt-arm`, `--rtl8238b-dump FILE` | a PoE board's controller: the chip type it reports, arming only by the firmware's other sequence, and a file for each image it takes |
| `--control SOCKET` | a test drives the clock over a socket (below) |
| `--map FILE` / `--check-banks MAP` | symbols, for `--control`; report constants read through the wrong code bank |
| `--flash-timing`, `--no-flash-timing` | make flash erases/programs take their real time, or don't (on with `--control`) |
| `--check-flash-busy` | report code or data read from the flash while it erases or programs (on with `--control`) |
| `--powercut-after N` | cut the power at the flash's next erase or program after N of them |
| `--flash-ops FILE` | log each erase and program |
| `--flash-secreg FILE` | what the flash chip's security registers hold |
| `--early-reset-hang --switch-init REG:MASK`, `--no-early-reset-hang` | a chip reset before that write hangs the chip, as an RTL8373 did, or doesn't (`--control` has the first on; without the second nothing hangs) |
| `--trace`, `--trace-sfr`, `--trace-reg`, `--trace-flash`, `--trace-nic`, `--trace-i2c`, `--trace-of`, `--trace-pse`, `--trace-reset` | trace output on stderr |
| `--print-flows` | print the compiled flow set at exit, its meters first |
| `--stats`, `--quiet` | summary counters; suppress the "unmodelled" log |
| `--cov FILE` | write which instructions ran, for `tools/cov_report.py` |

rtlsim exits with 0 when the program halts or the test client is done, 1 on an
option it can't use, 2 when the cycles run out, 3 when stdin closes after
input, 4 on a finding of `--check-banks`, 5 on a power cut, 6 on one of
`--check-flash-busy`, and 7 when a reset hung the chip. The head of
`src/main.cpp` has more on each option.

Where rtlsim is to listen (`--nic`, `--ofp`, `--control`, `--cable`), the socket
that an earlier run has left makes room. Any other file stays, and rtlsim doesn't
start.

`--ofp PATH` makes rtlsim the controller of an OVS bridge
(`ovs-vsctl set-controller BR unix:PATH`, `fail_mode=secure`): OpenFlow port N
is physical port N − 1, each port's link follows its OVS port, and rtlsim
installs the flows the chip's state compiles to and recompiles on any change.
Frames from unknown sources reach rtlsim once, and for a while all of those from
an address that has moved, to be learned into the chip's L2 table, so the
firmware's `l2` command shows what OVS forwards by. Frames for
the CPU are packet-ins; the CPU's own frames go out as packet-outs. The bridge
is normally set up by `tools/rtlswitch.py`, not by hand.

`--check-banks MAP` reports constants read through the wrong code bank (code
read as data, or a module's constant read with another bank mapped), using the
SDCC `.rst` listings next to the map. `--trace-reset` logs each chip reset with
its PC and whether `setup_clock()` had run since the last one.

## Under test control

    build/rtlsim --control /tmp/sim.sock --image fw.bin --board B.json --map rtlplayground.map

With `--control`, rtlsim listens on a UNIX socket and starts paused: the
firmware runs only when a request says so, and every input (UART bytes, a
frame, a link change) goes in at the firmware time it is given at. Nothing
reads the wall clock, so the same requests give the same replies, byte for
byte. Firmware time is the cycle count (31.25 M a second), written ms.µs.
The UART belongs to the socket, not stdin/stdout, and runs at the baud rate
the firmware programmed (87 µs a character at 115200): TI a character time
after each SBUF write, and input one character at a time, lost as on an 8051
if the firmware hasn't read the last. The protocol (one line per
request: `run`, `run until pc=|uart=|<sym> <op> <value>`, `time`, `peek`,
`poke`, `sym`, `uart write|read`, `nic`, `link`, `sfp`, `reg`, `phy`, `table`,
`stat`, `flash`, `holds`, `checks`, `cov`, `reset`, `powercut`, `quit`) is in
`src/ctl/control.h`. A wrong request gets an `err` and does nothing, also one
with a number that is too large or an address that isn't there.

`tests/rtlsim_ctl.py` is the Python client; its docstring has the API:

    from rtlsim_ctl import Sim
    with Sim(image, board=board, map=map_file) as sim:
        sim.run_until_uart(r"\n> $")
        sim.run(10)            # the prompt comes before cmd_editor_init(), which drops earlier input
        sim.uart_write("version\r")
        sim.run_until_pc("cmd_parser")
        ticks = sim.read_struct("ticks", [("v", "I")])["v"]

Coverage: `cov dump FILE` (or `--cov FILE` without `--control`) writes which
instructions ran; `tools/cov_report.py FILE --map rtlplayground.map` lists
the functions that ran, `--lines sched.c` a file's lines, `--require-lines`
and `--require-functions` fail on what didn't run, `--diff FILE2` compares
two runs by function; as a module, `Coverage(FILE, MAP)` gives the same to a
test. On a boot image with the loader, the loader's coverage is kept apart
(`--region boot` with the loader's map).

`tests/fw/test_control.py` (in `make test`; `make test-control CTL_IMAGE=..
CTL_BOARD=..` for another image) boots under control, checks the boot prints
what it prints without it, and runs its session twice for identical stamped
transcripts.

## Tests

| Target | Covers | Needs |
|---|---|---|
| `make test` | ISA vs host, bank mapping, control mode's requests, the sockets' paths, flash busy, coverage, the flash model, what a chip reset leaves behind, the port counters, loop detection, BPDUs, LACP and LLDP, spanning tree's port states, link aggregation, rate limits and storm control, port mirroring, IP multicast, a port's PHY, the VLAN and address tables, ageing, what comes in without Open vSwitch, the chip's count of learned addresses, a port's addresses when its link goes, its random number, the CPU's frames, the 8051's timers and interrupts, control mode and the early-reset model on a firmware image | SDCC |
| `make check-banks` | boot `FW_IMAGE` with the bank check; fails on any finding | a firmware image and its map |

The tests of the firmware itself (its boot against silicon, the network,
switching, IGMP, LACP, web updates, power cuts, the flash matrix, old vs
new, the VM booting it) are in [rtlpg-tests](https://github.com/sirmick/rtlpg-tests),
beside this checkout. They use this repository's simulator and libraries
(`build/rtlsim`, `boards/`, `tools/` with `simconsole.py` and `rtlswitch.py`, `tests/rtlsim_ctl.py`).

A busy machine makes the tests here slower, but doesn't make them fail: they wait
for what they need, not for a time that should be enough.

- **`tests/topo`** has `rtlswitch.py` read a topology: a board's module, the
  cables' names and sockets, both ends of a cable that is pulled, the switches'
  addresses, and the module that comes with what is plugged into an SFP cage. And
  it checks which Open vSwitch is started.
- **`tests/isa`** builds each program with SDCC (small/medium/large/stack-auto)
  and compares rtlsim's output with the host build's.
- **`tests/nic`** is the computer on the cable of `--nic`: whether the switch
  learns it, forgets it, and lets it in. And it floods the cable with frames:
  the firmware's clock doesn't run ahead of the wall clock.
- **`tests/bank`** exercises code and constants in BANK1-3 called across banks.
- **`tests/ctl`** asks for each of control mode's requests, in each of its
  forms, and makes a client's mistakes: wrong requests, a bad number, a client
  that goes away. And it gives rtlsim a socket's path where there is a file
  already.
- **`tests/flashbusy`** checks the rule that banked code doesn't run while
  the flash is busy, and **`tests/cov`** the coverage dump.
- **`tests/counters`** has a port's counters read as a firmware reads them,
  while frames pass on the wire or by Open vSwitch's count.
- **`tests/ofp`** stands in for OVS on the OpenFlow connection: which hosts
  stay learned when OVS connects anew, that many new ones are learned at once,
  that the flows change in one step, that a chip reset takes them back, that
  rtlsim reads while it waits to send, where a host is whose frames a loop
  brings in at two ports at once, and that a port which the firmware shuts is
  shut before it tells anybody.
- **`tests/uart`** measures how fast typed characters come in: as fast as the
  serial line has them, and the first one takes its time as well.
- **`tests/fw`** drives a firmware image through control mode
  (`test_control.py`) and the early-reset hang model (`test_early_reset.py`).
- **`tests/options`** gives rtlsim options that can't be right.
- **`tests/flash`** is the flash model's own test, on the host.
- **`tests/rldp`** checks the chip's loop detection without a firmware: what
  is a switch's own probe, and what a neighbour's.
- **`tests/rma`** follows BPDUs, LACP and LLDP frames through the compiled
  flows, and by the ways around them: forwarded, trapped to the CPU, dropped,
  and their source learned.
- **`tests/stp`** has a port in each of spanning tree's states: what comes in
  and goes out there, and whether its sender is learned.
- **`tests/trunk`** does the same with a trunk group: a frame goes out of one of
  its ports, and never back into it.
- **`tests/phy`** switches a port's PHY off and on: its link, its frames, and
  the port on the OpenFlow switch; reads what the PHY says of the link, and
  what a chip reset or a second chip's reset pin leaves of its settings;
  sets the speed and duplex that a port offers to the other end; and does the
  same with an SFP cage's module and SerDes, and each speed that these and the
  cable's other end can have. It takes a port down at its own end alone, too, by
  a copper module or by its MAC. And it has the two ends of a cable tell each
  other what they offer.
- **`tests/chip`** asks the chip as a firmware would, without one: the VLAN and
  address tables, and that the flows follow them, which addresses go with a
  port's link and which by a flush, also with `--stale-flush`, the flash's
  commands, its random number, where the CPU's frames go, what a chip reset
  leaves behind, and how long the switch keeps an address. It also holds what
  becomes of a frame without Open vSwitch against the compiled flows, for
  thousands of random ones.
- **`tests/multicast`** follows a stream to an IP multicast group in the table,
  one that isn't, and one with an entry for a single sender.
- **`tests/cpu`** has small programs for the 8051: its timers, asleep and
  awake, what else ends a sleep, and the extra interrupts 2 to 5.
- **`tests/limits`** checks the meters that rate limits and storm control
  become, which frames pass which of them, and how they reach OVS.
- **`tests/mirror`** has what a real switch copied to its mirror port of 303
  frames, and checks that rtlsim does the same.
- **`tests/sdcc-bugs`** holds two SDCC 4.6.0 miscompilations the ISA tests
  surfaced.
- **`tests/boards`** has `tools/mkboard.py` draft one board from each form
  RTLPlayground's machine sources have had, and every machine of the checkout.

## Licence

MIT (`LICENSE`). `third_party/mame/` is MAME's mcs51 core, unchanged, under
BSD-3-Clause (each file's header; `third_party/mame/UPSTREAM`).
