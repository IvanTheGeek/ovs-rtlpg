# rtlsim — an RTL837x switch, simulated as an Open vSwitch bridge

Status: phases 1-5 built, but for most of the chip's counters. The switch runs
as an OVS bridge whose flows are compiled from the chip's state. The CPU port's
NIC and the firmware's TCP/IP, the web UI, SFP modules and firmware updates all
work. See README.md.
Where this page describes something that isn't built, it says so.

## Goal

    rtlsim --image rtlplayground.bin --board boards/swgt024_v2_0_unmanaged.json [--map rtlplayground.map]

brings up **one switch**: the real, unmodified firmware image running on an
emulated 8051 (with code banking), the RTL837x switch core reproduced as an
OVS userspace-datapath bridge, and the chip's internal CPU NIC grafted onto
it. The result is literally a switch: front-panel ports are OVS ports, it has
an IP, the web UI / CLI / LLDP / LACP / STP all run from the firmware, the
serial console is rtlsim's stdin and stdout. Several of them, cabled to each
other (`tools/rtlswitch.py --topo`), make a network of switches to test
between.

Non-goals: PHY/SerDes analog behaviour, line-rate or latency fidelity, the
boot ROM, the stock (vendor) firmware (nice if it boots, not a target).

## Architecture

```
            rtlsim (one process per switch)                    ovs-vswitchd
 ┌───────────────────────────────────────────────────┐      (datapath_type=netdev,
 │  8051 core (MAME mcs51/dw8051, extracted)          │       one for each switch)
 │   ├ code: 0x0000-3fff common, 0x4000-ffff ← PSBANK │     ┌────────────────────────┐
 │   ├ xdata 48K RAM | flash window (SFR 0x97)        │     │ bridge sw-<name>        │
 │   └ SFR bus ─┬─ UART ──────────── stdio, a socket  │     │  fail_mode=secure       │
 │              ├─ timers / IRQs (EIE/EXIF/EIP)       │     │  no NORMAL/STP/LACP     │
 │              ├─ flash ctrl ───── flash file (NOR)  │     │                         │
 │              ├─ reg handshake A0-A7 ─┐              │     │  p1 p2 … pN  (veth/tap/ │
 │              ├─ SerDes 93/94, SMI C2-C5 → PHY model│     │   patch/real NIC)       │
 │              └─ NIC ring B3-B7 ──┐   │              │     └──────────▲─────────────┘
 │                                  │   ▼              │                │
 │  switch-core model: register file + behaviours     │   OpenFlow     │
 │   └ compiler: register state → desired flow set ───┼── (rtlsim is ──┘
 │  CPU port: NIC TX → packet-out, packet-in → NIC RX ┼──  the controller)
 └───────────────────────────────────────────────────┘
```

Three layers, deliberately separable:

1. **CPU** — runs the firmware; knows nothing about networking.
2. **Chip model** — SFR peripherals and the switch register file. The firmware
   only ever sees this layer.
3. **Fabric** — a pure function *register state → flow set*, plus a small
   OpenFlow controller that keeps OVS in sync and carries CPU-port frames.

OVS stays stock and unpatched. rtlsim is its controller.

## Layer 1: CPU

**Core: MAME's `src/devices/cpu/mcs51` (BSD-3-Clause), extracted.** It has
a `dw8051` variant (Synopsys DW8051: dual DPTR, CKCON) on the shared core,
which matches the Dallas-style SFRs the RTL837x firmware uses (CKCON 0x8e,
MPAGE 0x92, EIE 0xe8, EIP 0xf8, EXIF 0x91).

Extraction: the core touches the framework only through four memory spaces
(`m_program`, `m_xdata`, `m_sfr`, `m_idata` read/write_byte), an
`address_map` for SFR handlers, `state_add`/`save_item` (no-ops for us),
`logerror`, `standard_irq_callback`, `debugger_instruction_hook`, `BIT()`. A
thin shim (`src/shim/emu.h`: memory accessors over our own callbacks, an
SFR handler table, no-op state/save) lets the core's files stay unchanged,
so MAME fixes can be re-synced (`tools/sync_mame.sh`). The disassembler
(`mcs51dasm`) is there for traces.

Our variant, `rtl837x_cpu : dw8051`:
- `sfr_map()`: 0x80 (P0 on a stock 8051) is `SFR_FLASH_EXEC`, 0xa0 (P2) is
  `SFR_EXEC_GO` — remap. Add EIE/EIP/EXIF and the extended interrupt sources.
- `external_ram_iaddr()`: `movx @Ri` takes its page from MPAGE (0x92), not P2.
- Code banking: 0x0000-0x3fff common, 0x4000-0xffff a 48K window chosen by
  `PSBANK` (SFR 0x96, `& 0x1f`). Mapping (from `tools/imagebuilder.c`): the
  image starts with a 2-byte header, code at flash offset 2; bank *b*'s window
  is flash `0x4000 + (b-1)*0xc000`. **Verify** PSBANK=0 and the header offset
  against a flash dump and a boot on silicon.
- xdata: 48 KiB RAM; `MAP_FLASH_PAGE_TO_XDATA` (0x97) = 1 at reset maps
  0x4000-0xbfff to the flash image, the boot code clears it.

**Clock:** 31.25 M machine cycles a second (a four-clock 8051 at 125 MHz), so
the firmware's 1 ms tick is a real millisecond. With a peer on the wire it is
held to real time, so protocol timers (LACP, STP, ageing) interoperate;
without one it runs as fast as it can.

**Checkers:** `--check-banks MAP` compares every constant read with `movc`
with what the link put there (`src/sys/bankcheck.h`): the const-bank bug
class, caught at run time on the real binary. `--check-flash-busy` reports a
read of the bank window while the flash erases or programs. Not built: SP
overflow into idata variables, xdata reads before any write, xdata accesses
beyond 48K, writes to the flash window.

**Validation:** `tests/isa` runs programs built with SDCC and compares their
output with the same source built for the host. Not done: SDCC's own mcs51
regression tests, and ucsim on the same binaries.

## Layer 2: chip model

### SFR peripherals
| SFRs | Peripheral | Model |
|---|---|---|
| 0x98/0x99 (SCON/SBUF), T1/T2 | UART | stdin and stdout, a whole byte at a time; with `--control` the socket's, at the baud rate the firmware programmed. ^R ^R reset, XMODEM to the #852 loader work as on the bench |
| T0, T2, IE/EIE/EXIF | timers, IRQs | from the core, plus the switch and NIC interrupt sources |
| 0x80, 0x9a-0x9e, 0xa9-0xaf, 0xb1/0xb2, 0xbc | flash controller | SPI-NOR model over a file (`src/sys/flash_dev.h`, MIT; written for RTLPlayground's host tests and kept here): erase granularity, page-program wrap, chip-size wrap, JEDEC ID from the board JSON |
| 0xa0-0xa7 | switch register handshake | `EXEC_GO` 1/3 = reg read/write (16-bit addr, 32-bit data) → register file; `EXEC_STATUS` reads 0 at once |
| 0x93/0x94 + EXEC 5/7 | SerDes | register store; an SFP cage's port has a link only with a module in the cage, while its mode in the switch register 0x7b20 is one for the speed of the cable's other end (`sys/system.cpp` `offered()`) |
| 0xc2-0xc5 + EXEC 9/11 | SMI / MDIO | register store for each PHY; a copper port links at the best that its PHY and the cable's other end offer, not at all while the PHY is off, and the PHY's registers have the link's speed and duplex and the other end's offer (`sys/system.cpp` `negotiate()`) |
| 0xb3-0xb7 | NIC ring | CPU-port frames in and out (see Layer 3) |
| others | — | stored, and logged once as "unmodelled" |

### Switch register file
16-bit address, 32-bit data. Default behaviour: plain storage, every access
traced. Registers that need behaviour get a handler:
- **Indirect table access** (`TBL_CTRL` and its data registers): VLAN table,
  L2 table, and any others, kept as real tables. The execute bit clears itself,
  and read-back is filled from the table.
- **Link and port status**: from the PHY model; an SFP cage's from its module,
  its SerDes's mode and the speed of the cable's other end. The firmware can
  force the link of a port's MAC down (`0x6344`, and 4 on for each port).
- **MIB counters** (`STAT_*`): a port's frames and bytes, from OVS's port
  stats, which rtlsim asks for four times a second, or from the wire with
  `--nic`. OVS doesn't say which frames were unicast, multicast or broadcast,
  nor their sizes: those counters read 0, and so do the errors and drops.
  What comes over a veth isn't always as on a cable: a short frame has no
  padding, so that it counts for fewer bytes, and what a host with TSO on
  hands over in one piece, up to 64 KB, is one frame. What comes to a port
  without a link of its own (below) doesn't count, though OVS has it. A chip
  reset clears the counters. A port has 52, and the next port's follow.
- **Reset** (`REG_RESET`, chip reset): resets the CPU, and puts the registers,
  the tables and the chip's own PHYs back to their start, as at power-on. Flash
  and xdata persist, and so does a PHY in another chip. A copper port has its
  link until the firmware switches its PHY off and on again, as it does at its
  start.
- **An RTL8224's reset** (a GPIO pin, if the board file names it): its four PHYs
  are as at power-on again, and have no link while the pin is low.
- **Random number** (`RAND_NUM*`): 48 bits, new ones when bit 3 of `RLDP_RLPP`
  asks for them. The seconds counter.

**Boot-time state:** a register reads 0 until it is written, but for the few
whose reset value is known from silicon (`seed_chip()`, `src/sys/system.cpp`).
RTLPlayground's `regget` reads more of them off a bench board; avoid
clear-on-read registers. Registers the firmware polls for a bit are found via
the "unmodelled" log and given handlers.

Trace format (one line each, also from silicon's `REGDBG` build for diffing):
`R 0x1234 -> 0x00ff0001`, `W 0x1234 = 0x…`, `SDS/SMI/FLASH …`, with the C
function from the map file.

## Layer 3: fabric (OVS)

### Compiler: register state → flow set
A pure function of the register file, the tables and the board
(`src/fabric/compiler.h`). It produces a complete, readable flow set
(ovs-ofctl-like text, `rtlsim --print-flows`); golden tests check the text
for firmware configurations without OVS (rtlpg-tests's `fabric/`). The controller
installs only the difference to what is installed (adds, strict deletes), as one
OpenFlow bundle: OVS takes all of it at once, so no frame meets a part of an
update. Before, a change of one port lost other ports' frames: the flood rules
match on the isolation mask, which leaves out the ports that aren't forwarding,
so the old rule went before the new one came. What a copied port sends got lost
in the same way while a mirror was switched on or off. If OVS refuses a bundle,
it gets all flows anew, one by one. A bundle can't have meters: a new one comes
before it, and one that no flow names anymore goes after it. With a new
connection the old ones go first, so nothing is limited for that moment.

It reads while it waits for room to send. OVS reads nothing while 100 of its own
answers and notices wait for room, so each could wait for the other once some
hundred hosts come or go at the same time: the whole simulated switch stood
still, until OVS gave up after 10 s.

A port that the firmware shuts is shut before anybody hears of it. On the chip it
is shut at once. OVS lets frames pass by its old flows until it has gone through
what it knows, up to 5.3 ms after it said that it has the new ones (3.5.0, with
other flows changing meanwhile, or 24 busy programs on 16 processors). In that
time a neighbour could hear of it from the firmware and open a port of its own,
and a ring of switches was a loop for a moment. So the firmware's frames wait
until OVS has said so (`OFPT_BARRIER_REPLY`) and then answered ten more such
questions, one each millisecond at most, and so does the opening of another port.
That takes about 12 ms, and longer on a machine that is so busy that OVS is late
with everything. Nothing waits after any other change. And the hosts' frames
never do, nor the chip's own loop probes, nor what goes out on `--nic`'s wire.

Built:
| Table | Job | From |
|---|---|---|
| 0 classify | nothing from a port that is down at its own end alone; BPDUs, LACP and LLDP as the chip is told (`src/sys/rma.h`): a trapped one → the CPU alone, as it came in, a dropped one nowhere, and both on to table 2 for their source to be learned; a port that isn't forwarding takes in BPDUs only, and trapped IGMP; while it is learning, every frame goes on to table 2 for its source to be learned; accepted frame types; the PVID pushed as a tag on untagged and priority-tagged frames; ingress VLAN filter (tagged: only the port's VLANs; untagged: only if the PVID's VLAN has the port); the port's isolation mask into metadata | `RMA*_CONF`, `MSTP_STATES`, `IGMP_PORT_CFG`, `RTL837x_REG_INGRESS`, `VLAN_CTRL`, `VLAN_PORT_IGR_FLTR`, PVID regs, `PORT_ISOLATION`, VLAN table |
| 1 learn | (VID, src MAC) known on this in_port → on; else, or if that address has just moved, also a copy to the controller | L2 table |
| 2 L2 | what table 0 trapped or dropped ends here, and what came in on a learning port; trapped IGMP → the CPU alone, as the frame came in; known unicast → its port, if the isolation mask allows (else drop); the CPU's MAC → CPU | `IGMP_PORT_CFG`, L2 table, untag mask |
| 3 flood | the VLAN's members the isolation mask allows: tagged ones and the CPU first, then `pop_vlan` and the untagged ones | VLAN table |
| 4 to 8 limits | what a port takes in (4), storm control (5, and 6 for known groups), what a port sends out (7), the port that OVS picked of a trunk group (8): only where a port has such a limit, and the tables above look there by a `resubmit` | `IGBW_*`, `EGBW_PORT_CTRL`, `STORM_*`, the chip's meters |

IPv4 multicast has flows in table 2 as well: a snooped group goes to its
members, and what an unknown one does is the port's lookup-miss action
([doc/igmp-multicast.md](doc/igmp-multicast.md)). Nothing leaves through a port
that isn't forwarding (`MSTP_STATES`). With loop detection on, table 0 hands
its probes to the chip's own engine (`src/sys/rldp.h`), from a blocked port too.

**Learning lives in the chip model, not in OVS's `learn()`.** A frame from an
unknown source reaches the controller from table 1. rtlsim learns it into the
chip's own L2 table, as the hardware would, and the next compile gives it its
flows, one compile for all that a poll brought. The learn flow's
`idle_timeout` is the ageing time, and its FLOW_REMOVED ages the entry out;
one for a flow installed before OVS connected anew doesn't (each installation
has a cookie of its own). On a port that OVS doesn't have, the table does that
itself, by the firmware's seconds (`second()`, `src/sys/tables.h`). A port
that loses its link takes the entries learned on it along, as on the chip, and
a trunk group's go with its last link, or with a port that the firmware takes
out of it without one. Open vSwitch tells of a new link after the first frames
that it brings: those are learned once it does. So the firmware's `l2`
command, which reads the L2 table through `TBL_CTRL`, shows exactly what OVS
forwards by, with no conversion from flow dumps. The chip's count of each
port's learned addresses is taken from that table, too. The cost is the first
frame of every new source going through the controller. The CPU's own frames
get the same lookup in the NIC model, against the same tables, and leave only
by ports that are forwarding; those for a port the firmware names, such as
BPDUs, by any.

An address that moves costs more. A loop brings a frame in at a second port
within microseconds, when OVS has no new flows yet: known on one of the two
ports, the address would be taken to the other, and a broadcast later back. The
chip has it where the last frame came in, always. So once an address has moved,
its flow has the controller told of each frame, until 100 in a row came in at one
port. And when it moves again, the flows follow 5 ms later: by then a loop has
mostly brought it back. Without that, a broadcast storm would be a new set of
flows for every frame.

**A trunk group (LAG) is one port** (`src/sys/trunk.h`, from `TRK_MBR_CTRL`).
Wherever the flows send a frame to one, OVS picks the member: its `bundle`
action hashes the frame's MACs, VLAN, IP addresses and TCP ports, and takes a
port that has a link. One that is down at its own end alone OVS has as up, so
the flows leave it out. Table 0 puts the ingress port's group into metadata: the
group is left out of where the port's frames may go, and table 1 knows an
address on all of its ports, or, once its own port has lost its link, on that
one alone, so that the next frame takes it to another. The frames that rtlsim
switches itself, the CPU's and other switches' loop probes, take the lowest
member with a link.

**A limit is an OVS meter** (`src/fabric/limits.h`, which also says what is
known of the chip's and where OVS's differ): a port's rate in and out
(`IGBW_PORT_CTRL`, `EGBW_PORT_CTRL`), and each kind of storm control
(`STORM_CTRL` and the chip's 64 meters). The meters' flows are in tables of
their own, where the others look by a `resubmit`, and only if a port has such a
limit. A meter that drops a frame ends the whole action list. That is right for
what a port takes in and for a storm. What one port sends out says nothing about
the others, so there each output has a `clone` to itself, with the meter in it;
and of a trunk group, `bundle_load` picks the port first. The CPU's own frames
pass no meter. A port that drops what is over its rate lets 64 KB in at once, as
the chip does. With flow control, and on the way out, the chip has the sender or
the frames wait. Nothing can wait here, so a quarter of a second's worth gets
through at once: with less, TCP doesn't come near the rate.

**A mirror port's copy goes out last** (`src/sys/mirror.h`, which has the rule as
it was measured on a switch, and what is assumed). A flow in table 0 has the
frame go through all the others first, by a `resubmit`, and then look into table
9. There the copy goes out, if one is wanted and the mirror port hasn't had the
frame. Two bits in metadata say so. They are set where a frame leaves by the
mirror port, or by one whose sent frames are copied: there `bundle_load` picks
the port even if it is the only one, since it never picks one without a link,
and table 8 has the marks and the output. Register 1 has the VLAN tag for the
copy, as the frame came in or as it leaves by the copied port. Of several copied
ports it is the lowest one's, though those with a tag send first: each has a bit
of its own in metadata, and leaves the register alone if a lower one's is set.
If the mirror port has a limit on what it sends out, copies pass a meter of
their own before it: on the chip fewer of them can wait than of other frames.
Open vSwitch has mirrors of its own, but no OpenFlow message sets them, and the
port that such a mirror sends to gets nothing else; the chip's does.

Still to do: per-port learning off, the egress tag mode (`VLAN_PORT_EGR_TAG`),
the firmware's static entries for 01:80:c2:00:00:00, and the registers for the
ageing time (300 s here, `--ageing S` for tests). What these mean on a chip is in
[doc/what-is-modelled.md](doc/what-is-modelled.md). Unknown: whether a full L2
table floods (it does here).

Note: `isolate P PORTS` writes exactly that mask, without the CPU port, so
port P can't reach the switch's own address afterwards. That's the
firmware's doing, and silicon presumably behaves the same; `isolate P off`
puts the CPU back.

### CPU port and NIC
- Frames to the CPU (traps, the CPU's MAC, floods that include the CPU) leave
  OVS as **packet-in**. The ingress port is in the metadata. rtlsim builds the
  NIC RX descriptor (with the source port) and raises the NIC interrupt.
- Frames the firmware sends: the TX header gives a destination port mask
  → **packet-out** with `output:` actions; or "normal lookup" → the NIC model
  looks the frame up in the chip's tables (`src/sys/nic.h`), and a packet-out
  goes to each port that gives.
- No extra OVS port, tap or privilege is needed for the CPU.

So the switch's management IP is reachable from any front port, through the
fabric, as on silicon: ARP floods reach the CPU, the reply is a packet-out.
Reach it from the host by putting a veth or tap with an address in the same
subnet on a front port.

Without the fabric, `--nic PATH --nic-port N` wires one front port straight to
the CPU over a socket (`src/sys/nic.h`). The CPU gets a frame from it, and the
L2 table learns its source, by the same rules that the flows are compiled from
(`src/sys/intake.h`; so it is with `nic inject`), and the CPU's frames go to it
if the pmask or the VLAN says so, with the VLAN's untag mask applied.

### The CPU port's ring (RTLPlayground rtl837x_nic.c, doc/CpuPort.md)
The NIC has its own packet memory on the ASIC side, which the 8051 reaches
only through a DMA engine in SFRs: 0xb3/0xb4 the xdata address, 0xb5/0xb6
the ring address (bit 15 set: the TX area), 0xb7 the number of 8-byte words
(writing starts it, it reads 0 when done; a frame of up to 2040 bytes per call).
- **RX ring:** 0x500 slots of 8 bytes (0x0000-0x27ff, 10 KiB). Each frame is
  an 8-byte descriptor (seq, -, -, port in bits 3:0, length LE, -, -) and the
  frame, padded to 8; the hardware wraps a transfer that crosses the end.
  `NIC_RX_BUFF_DATA` (0x7874) is nonzero while frames wait,
  `CPU_RX_CURR_PKT` (0x787c) the current frame's slot, `NIC_RXCMD` (0x784c) =
  1 releases it. A frame arrives with the CPU tag after the MACs (0x8899,
  version 4, reason, flags, port) and an 802.1Q tag after that (the PVID if it
  came in untagged), so the EtherType is at offset 24.
- **TX area:** 0x7fe slots. `CPU_TX_CURR_PKT` (0x7890) is where to write; the
  firmware DMAs its descriptor (seq, 0x07 = offload the checksums, -, -, length
  LE, -, -) plus the frame there and writes `NIC_TXCMD` (0x7850) = 1. A frame
  with the CPU tag (EtherType 0x8899) goes out to its pmask (or, with ALLOW,
  is looked up and limited to it); any other frame is switched as if it came
  in on the CPU port.
- **Interrupt:** `NIC_INT_STS` (0x7854) bit 1 RXIS, write 1 to clear; mask
  `NIC_INT_MSK` (0x7858) bit 1. It drives INT1, level-triggered: the ISR masks
  EX1, the main loop drains up to 4 frames per pass and unmasks when the ring
  is empty.

**How fast.** The 8051 is a four-clock DW8051 at 125 MHz: 31.25 M machine
cycles/s, ~15 MIPS. The 10 KiB RX ring holds ~6 full-size or ~140 minimum
frames: at 2.5 Gb/s that is ~33 µs of traffic, so a flood towards the CPU
overflows it within one main-loop pass. Hence the traps and storm control.

Measured on rtlsim (rtlpg-tests's `make net`, the SWTG024AS compact image against
Linux in a netns). The cost is the CPU's busy machine cycles from a frame
landing in the ring to the reply's `NIC_TXCMD`. In rtlsim DMA, register
handshakes and flash reads are instant, so silicon is somewhat slower:

| frame in → reply out | machine cycles | time |
|---|---|---|
| ARP request → reply | ~5,100 | 164 µs |
| ICMP echo → reply | ~4,550 | 146 µs |
| TCP SYN → SYN-ACK | ~6,300 | 203 µs |
| HTTP GET → first segment | ~275,000 | 8.8 ms |
| TCP ACK → next full segment (1460 B) | ~154,000 | 4.9 ms |

- Small frames: a few thousand a second, as estimated. Ping's RTT is 0.4-0.7 ms.
- uIP doesn't check checksums on input: the IPv4 header check is commented
  out and TCP has none; only a nonzero UDP checksum is checked. On output the
  ASIC fills in the IPv4 header, TCP and ICMP checksums (uIP turns an echo
  into its reply without fixing the ICMP checksum). The old estimate of
  ~0.5 ms per inbound segment for checksums was wrong.
- A served segment costs ~100 cycles a byte, nearly all in
  `flash_read_bulk()` (the web UI is gzipped in flash) and SDCC's
  generic-pointer `memcpy()`. That bounds TCP: app.js (53 KB) comes in at
  270-280 KiB/s, which is the CPU's speed. uIP keeps one segment in flight,
  but Linux ACKed every segment at once: wall time matched CPU time, with no
  delayed-ACK stalls in these transfers. The ~36 KB/s estimate assumed stalls
  that didn't happen.
- The web UI, after the login (0.04 s): `/` and `/app.js` (8 + 53 KB) in 0.24 s.
- Before RTLPlayground b0fcf85 the firmware never idled after its boot.
  With the fix these numbers are unchanged: the work per frame was real; only
  the spinning between frames went away.

Frames per reply come from `--trace-nic` (one line per frame; a TX line has
the busy cycles since the last RX).

### Bridge setup
`--ofp PATH` (`src/net/openflow.h`): rtlsim listens. OpenFlow port numbers are
physical port + 1 (OpenFlow has no port 0), and the bridge is set up from
outside: by `tools/rtlswitch.py` from the board file, on a private
ovsdb-server and ovs-vswitchd (`tools/privovs.py`) run as root in a network
namespace of its own. rtlsim runs as the user; it doesn't need to reach
OVSDB.
OVS sees rtlsim's socket because UNIX sockets don't belong to a namespace.
The veth's host end needs `ethtool -K tx off`: the userspace datapath
passes on the partial checksums Linux leaves for offload.

Not built: rtlsim creates `sw-<name>` on start: `datapath_type=netdev`,
`fail_mode=secure`, `other-config:disable-in-band=true`, no STP/RSTP/LACP, and
controller `unix:/run/rtlsim/<name>.sock`. It adds the front-panel ports the
board JSON and the topology ask for. Initially through `ovs-vsctl`, later
perhaps through the OVSDB IDL.

Link up/down: `ovs-ofctl mod-port … up|down` or the peer's carrier → the PHY
model → the firmware's link interrupt/poll. And the other way: when the
firmware switches a port off, or sets it to a speed that the peer doesn't have
(`--link`, else up to 1G, or in an SFP cage what the module has), rtlsim takes it
down on the bridge (PORT_MOD), so that its peer loses the link, and up again
later. It leaves a port alone that was down before, a pulled cable. One pulled at
the bridge's end while the port is off comes back with it. A port that has no link
at its own end alone, behind a copper module or by its MAC (`sys/system.cpp`
`ends_down()`), stays up on the bridge, so that its peer keeps the link, and
passes nothing, in or out (`OFPPC_NO_RECV`, `OFPPC_NO_FWD`; and a flow in table 0
drops spanning tree's frames, which OVS would let in all the same).

What a port offers to its peer has no place in OpenFlow. Two rtlsims on one cable
tell each other themselves (`--cable`, `src/net/cable.h`): a datagram to the other
end's socket whenever the firmware has the port begin to negotiate, or switches it
off, and that end answers with what it offers. From then on each goes by that and
not by `--link`. If they have nothing in common, both ports stay up on their
bridges and pass nothing: each end knows by itself that it has no link, so the
carrier has only to say whether the cable is in.

**Datapath:** whoever makes the bridge chooses it; the controller doesn't
depend on it: flows, groups, meters, packet-in/out behave the same.
`netdev` (userspace) needs no kernel module or privileges, for CI and
containers; `tools/rtlswitch.py` uses it. `system` (kernel) forwards in the
kernel flow cache. Only the first packet of a new flow, learning and CPU-port
traffic go to userspace. The switch VM (`tools/vm`) uses it.

With `fail_mode=secure`, installed flows survive an rtlsim crash or restart:
the fabric keeps forwarding without its CPU, as silicon does when the 8051 hangs.

### Deployment: Proxmox virtual switch fabric
An idea, not built. Proxmox uses OVS with the kernel datapath. An rtlsim
bridge on it is a virtual switch you can swap with a real one. VM NICs and
physical NICs are its front ports. It has the same firmware, `config.txt`,
web UI/API and management IP as a silicon switch, so existing configs and
tooling don't change.
- VLANs come from the switch's config, not Proxmox's per-NIC `tag=` (OVSDB
  port tags only affect `NORMAL`, which is never used).
- To check: how qemu-server attaches a VM tap to an OVS bridge it didn't
  define. Either declare the bridge in `/etc/network/interfaces` and let rtlsim
  take it over at start, or have rtlsim create it before VMs start (systemd ordering).
- Not built for performance: multicast floods or learning storms make many
  upcalls. Fine for a small fabric, unmeasured beyond that.

## Inputs

### Firmware image
The full flash image (512 KiB / 1 / 2 MiB) as the flash file's initial content,
or `--flash state.bin` to keep a persistent flash between runs (updates,
saved config, loader). Optional `--map`/`--cdb` for symbols and the bank checker.

### Board JSON
The hardware that is *not* in the image. The firmware carries its own `struct
machine` (port mapping, SFP pins, LEDs); the JSON describes what is actually
on the board, so a wrong machine file shows up as a misbehaving switch.
```json
{
  "name": "poe_2g040210gsm",
  "model": "MokerLink POE-2G040210GSM",
  "chip": "RTL8372",
  "uuid": "0x69253500", "lot": "0xcf000000",
  "flash": { "size": "2M", "jedec": "ef40" },
  "factory_mac_at": "0x1FC000",
  "reset_gpio": 48,
  "ports": [
    {"phys": 4, "front": "1"}, {"phys": 5, "front": "2"}, {"phys": 6, "front": "3"}, {"phys": 7, "front": "4"},
    {"phys": 8, "front": "5", "sfp": {"slot": 1, "detect_gpio": 38, "los_gpio": null, "i2c": [39, 40], "module": null}},
    {"phys": 3, "front": "6", "sfp": {"slot": 2, "detect_gpio": 37, "los_gpio": null, "i2c": [41, 40], "module": null}}
  ],
  "chips": [ {"type": "rtl8238b", "i2c": [47, 46], "addr": "0x20"} ]
}
```
It describes the hardware, not the firmware, so old and new firmware run on
the same file: the board data the firmware carries (`struct machine`, whose
form changes with firmware versions) is the firmware's business, and a wrong
one misbehaves as it would on silicon. `tools/mkboard.py` drafts the files
from RTLPlayground's machine sources: chipset, port map, SFP wiring, factory
MAC offset, reset pin, and the extra chips (an RTL8373 board's RTL8224, with
the pin that resets it if the source names one, and an RTL8238B where the init
code loads one). The source doesn't give the
flash size, but the tables of devices in RTLPlayground's `doc/` do for most
machines (a table in the tool for a few more, 2M assumed otherwise): it
matters, since RTLPlayground's firmware can't be updated from its web page
with less than 1 MB. The UUID and lot come from the machine name, so boards
don't share a MAC. `boards/` has a draft for each machine. rtlsim reads
`chip`, `revision`, `uuid`, `lot`, `flash`, `ports` with `phys`, `front`,
`sfp` and `speed` (`10g` for a copper port with a 10G PHY; the others do
2.5G), and of `chips` the RTL8238B (a stub, `src/sys/rtl8238b.h`) and the pin
that resets an RTL8224 (`reset_gpio`). The bench board
(`swgt024_v2_0_unmanaged`) is also built in.
`--sfp SLOT=EEPROM.bin` inserts a module (`tools/mksfp.py` writes one).

### Topology file (tests, several switches)
```yaml
switches:
  a: { image: build/a.bin, board: boards/swgt024_v2_0_unmanaged.json }
  b: { image: build/b.bin, board: boards/poe-2g040210gsm.json }
links:
  - [a.5, b.5]                                    # from SFP cage to SFP cage: each gets a module
  - [a.4, b.4]
hosts:
  h1: { port: a.1, ip: 192.168.10.11/24 }       # netns + veth
  h2: { port: b.2, vlan: 10, ip: 10.0.10.2/24 }
  wrt: { port: a.3, qemu: openwrt-x86.img }     # a VM as a peer: not built
```
`tools/rtlswitch.py --topo`, `Net`: switches (image, board, flash,
ip, extra args), links and hosts (ip, vlan). Each
switch keeps its own namespace and OVS, so a cable is a veth pair rather
than a patch port: one end is a port of each bridge, and pulling it (`ip
link set END down`) takes the carrier from both sides, as a real cable
does. Its two ends tell each other what they offer (`--cable`). On a busy
machine OVS 3.5.0 can miss a pulled cable for good, but not if its namespace has
an address, so `lo` is up there.
A loop in the topology floods until the firmware blocks a port of it:
turn STP or loop detection on before cabling one.

## Testing

- **Unit:** core ISA (SDCC programs vs the host), bank mapping, each SFR
  peripheral, compiler goldens (register state in → flow text out).
- **Boot:** the boot log matches a silicon serial log line for line
  (rtlpg-tests's `fw/golden/`); the bank checker stays silent; the "unmodelled" list is reviewed.
- **Register traces:** run a CLI script on the sim and on silicon (`REGDBG`) and
  diff the traces.
- **Behaviour**, in rtlpg-tests: VLAN tagged/untagged/PVID/leaks; L2 learn and
  ageing; isolation; two switches cabled, and three with STP, in a row and in
  a ring whose cables are pulled, or whose root, a fourth one, is switched off;
  LAG between two sims and against Linux bonding; IGMP snooping; loop detection;
  rate limits and storm control; port mirroring; web UI and API; firmware update,
  and power cuts in the flash model; loader XMODEM. Not yet: LLDP neighbours.
- **Hybrid:** add a physical NIC to a sim bridge and cable it to a bench switch.
  Run the same tests sim ↔ silicon. This is the calibration loop for the
  register semantics.

## Phases
1 to 5 are done.
1. **Core:** extract mcs51 + shim, dw8051 → rtl837x variant, banking, ISA tests.
2. **Boot to prompt:** UART pty, timers/IRQs, flash file, register handshake
   with the seeded register file, traces, bank checker. Done when the
   SWTG024AS image's boot log matches silicon and the CLI answers.
3. **On the wire:** OVS bridge + controller, ports from the board JSON, PHY
   link, NIC ↔ packet-in/out. Done when you can ping the switch IP and load the web UI.
4. **Fabric I:** VLAN, PVID, frame types, ingress filter, L2 learn/static/ageing,
   flooding, isolation. Done when the VLAN tests pass and match silicon traces.
5. **Fabric II:** STP states, traps, IGMP, loop detection, LAG, rate limits and
   storm control, port mirroring. Of the counters, a port's frames and bytes.
6. **Networks:** the topology runner is there, with tests of two to four
   switches, in a row and in a ring; hybrid with the bench isn't.

## Decisions
- **Language:** C++20 for rtlsim (the MAME core is C++). Debian ships no
  libopenvswitch-dev, so the controller speaks a minimal OpenFlow 1.3 itself
  (hello, echo, features, packet-in/out, bundles, flow-mods); flow text can
  also go through `ovs-ofctl`.
- **Licence:** MIT (`LICENSE`), as RTLPlayground and the flash model
  (`flash_dev.c`). MAME's mcs51 (`third_party/mame/`) keeps its BSD-3-Clause,
  in each file's header.
- **Repo:** github.com/sirmick/ovs-rtlpg. Developed on Linux with taps,
  network namespaces, KVM and userspace OVS.

## Open questions (resolve on the bench)
- PSBANK=0 mapping, image header offset, exact interrupt vectors and sources.
- The 8051 clock (CKCON, timer reloads vs measured tick).
- NIC, modelled after `rtl837x_nic.c`; still unknown: whether the RX length
  counts the FCS (rtlsim leaves it out, and pads to 60 first), descriptor
  bytes 1-2 and 6-7, whether `NIC_RX_BUFF_DATA` counts slots or bytes,
  whether the ASIC fills in UDP checksums, whether TX DMA wraps.
- ~~Whether OVS accepts packet-out `in_port=CONTROLLER` + `resubmit`~~: it
  does (OVS 3.5, OpenFlow 1.3): the frame enters table 0 with
  `in_port=CONTROLLER` and runs through the pipeline. rtlsim looks the
  CPU's frames up itself, so it doesn't use this.
