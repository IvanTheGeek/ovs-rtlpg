# What rtlsim models, and how sure each part is

A test that passes here says that the firmware works with this model of the
chip. How much that says about a switch depends on the part of the chip the
test leans on. Each part below is one of these:

- **measured**: a real switch was seen to do it;
- **from the firmware**: RTLPlayground's code or documents say so, and the
  firmware works on real switches with it;
- **assumed**: the likeliest reading, which nobody has checked.

The files named have the details. A register that nothing below models is
plain storage: a write is kept and has no effect, and the first access is
logged ("unmodelled").

## The processor and its memory

| Part | How sure | Not modelled, or open |
|---|---|---|
| The 8051, at 31.25 M machine cycles a second | MAME's core; `tests/isa` compares its results with the host's | Register accesses, the packet DMA and flash reads take no time, so a real switch is somewhat slower |
| Its three timers and its interrupts, asleep and awake (`tests/cpu`) | an 8052's manual, and the DS80C320's for the extra interrupts; measured on an RTL8373: the 200 Hz tick's rate, and that nothing in the chip raises the extra ones | Of a waiting extra interrupt with a high priority and a standard one with a low one, the standard one's handler begins first |
| The serial port: what is typed comes in at the speed that the firmware sets, from the first character on | the 8051's manual; what gets lost of commands pasted at once measured on an RTL8372 | Without `--control`, what the firmware prints takes no time, and a character that it hasn't read yet waits, where a chip loses the next one |
| Code banks | from the firmware (its image builder and loader) | The bank stack at SFR 0xbb: assumed |
| The flash chip: erase, program, page wrap, ids, a power cut at any step | its datasheet | |
| Flash times, with `--flash-timing` or `--control` | datasheet, and writes measured on an RTL8373 (`src/sys/flashctl.h`) | Without either option everything is at once |
| Banked code reads 0 while the flash is busy | measured, RTL8373 | |
| Values after a reset: port states, loop detection, the trap's port, LACP frames dropped, the longest frame, both SerDes off | measured (`seed_chip()`, `src/sys/system.cpp`) | Every other register reads 0 until it is written |
| What a chip reset, the firmware's or `--control`'s, leaves of the settings: none, so that one that wasn't saved is gone; the flash and its controller, xdata, and the PHYs with their links stay | the switch's registers measured, by four that an RTL8372's firmware writes on a command only (`chip_reset()`, `src/sys/system.cpp`); the VLAN and L2 tables and a PHY's link, RTL8372; xdata and the flash's controller, RTL8373 | A PHY's settings stay here. On an RTL8372 a copper port that was set to 100 Mbit/s is back at its own speed after the firmware's restart |
| The random number: 48 bits, the same ones until the firmware asks for others | measured, RTL8372 (`src/sys/switch_core.cpp`) | What it is before the first time: 0 here. Every run of rtlsim has the same ones, so that a test can be repeated |
| A reset before the switch is set up hangs the chip (`--early-reset-hang`) | measured, RTL8373 | Why it hangs isn't known; the end of the firmware's set-up stands in for it |

## Switching

| Part | How sure | Not modelled, or open |
|---|---|---|
| VLANs, PVIDs, accepted frame types, ingress filter, isolation | from the firmware; where a frame goes that is untagged, tagged, or in a VLAN there isn't, measured on an RTL8372, and that a tag with VLAN number 0 counts as none: the frame is in the port's own VLAN, and a port for tagged frames only turns it away | With `--nic` and in test control the same rules hold for what the CPU gets and for who is learned (`src/sys/intake.h`), but nothing goes from one port to another |
| The L2 table: layout, lookup, walk, flush, the count of each port's learned addresses; a port that loses its link forgets them, a trunk group with its last one, and a port without one that is taken out of its group | from the firmware; deletes, what a read leaves behind, the counts and a lost link measured on an RTL8372 and an RTL8373, that a read deletes the entry, too, whichever it is, while the clear bit is set (bit 18 of `0x5cb0`), a group's links, and that an address is at the port where its last frame came in, also when a loop brings in two at once (of 10 frames to a host whose broadcasts came back by a port in the learning state, none arrived), on an RTL8372. So were the rows of four places, which an address and a multicast group have by a rule (`l2_bucket()`, `src/sys/tables.cpp`), with 80 addresses and two groups, and the 64 places behind the 4,096 for those whose row is full | Assumed of these 64: that an address stays there when its row has room again, that the counts of learned addresses include them, and that bit 5 of `0x5350`, by which the chip doesn't use them, holds for what the firmware writes as well. What the chip says when a write finds no place isn't known: here it says nothing. Of the eight ways to ask for an entry (bits 16 to 14 of `0x5cb0`), named as in Realtek's driver, RTLPlayground's firmware uses the one by an address and the walk for unicast addresses. On an RTL8372 each of the others gave what its name says, too. One that finds nothing has gone once round the table and ends at the place before the one it began at, there and here, and the read of an empty place ends at that place. The words of an entry that is gone stay in its place on the chip; here they are 0. A flush whose ports and go come in one write to `0x53d4` clears those ports here; an RTL8372 takes the ports that the register had before, one in seven to one in three times, and does it right when they are written first. `--stale-flush N` has every Nth one go wrong so. That a lookup by an address deletes nothing while the clear bit is set is assumed; no firmware here does one then. The ageing time is 300 s here, or `--ageing`, by Open vSwitch's clock on its ports, and else by the firmware's; on an RTL8372 the age that an address starts with (`0x5350`, bits 2:0) times the length of a step (`0x5354`, in units of 28.4 ms), which is 299 s with its own values, and a port's bit in `0x5358` turns it off there. With `--ofp`, what is for an address that moves again goes to its old port for 5 ms more. And the first time that a loop brings an address back to the port where it was known, it goes to the loop's other port. A port's limit of learned addresses, which the firmware sets to the whole table |
| STP's port states: only a forwarding port passes frames; that and a learning one learn who sent them | measured, RTL8372; BPDUs on a blocked port, RTL8373 | While IGMP is trapped it reaches the CPU from a port that isn't forwarding, too, and RTLPlayground's firmware then drops it. What the CPU sends doesn't leave by one, to all or to one address: a web page that turns spanning tree on gets its answer after 5.1 s, here and on an RTL8372, since its own port is closed for 3 s, and then the firmware sends the answer once more. With `--ofp`, Open vSwitch goes by its old rules for up to 9 ms after the firmware has shut a port. So what the firmware sends then waits until the port is shut for certain, about 12 ms, and so does another port that it opens: a neighbour can't hear of it too early. If none was shut, a port opens after half a millisecond as a rule, and after up to 9 ms when another rule has changed just before |
| BPDUs, LACP, LLDP: passed on, kept for the CPU, or dropped; the source is learned in any case | measured, RTL8373 (`src/sys/rma.h`); the learning, RTL8372 | |
| Link aggregation, static and LACP: a group's ports are one link | from the firmware's documents, with real switches (`src/sys/trunk.h`); that a group sends nothing by a port that is down at its own end alone, with its MAC's link forced down, measured on an RTL8372: all 64 conversations took the other port | Which port a conversation takes: here Open vSwitch's hash picks it, whatever the firmware sets. An RTL8372 picks one of two by the lowest bit of every half byte in the MACs, IP addresses and ports: by whether the number of ones is odd. An address is listed at the port where it came in first, while its link is up; on the chip at that of the last frame, as here for a while after it has moved to the group |
| IGMP snooping and IPv4 multicast | measured, RTL8372 and RTL8373 ([igmp-multicast.md](igmp-multicast.md)) | The chip's flood masks: an RTL8372's CPU gets no IPv4 or IPv6 multicast but the trapped IGMP, as the firmware leaves it out of `0x5368` and `0x536c`, and here it gets all that floods. The chip's router ports; IGMPv3 on a switch. A frame whose MAC address isn't that of its group's IP address goes by the MAC address alone on an RTL8372, and here with `--nic` and in test control; with `--ofp` it goes by the IP address, so that one to 224.0.0.x for a single computer goes to every port while any port drops or traps unknown groups |
| Rate limits of a port, in and out, and storm control, with `--ofp`: what is over the rate is dropped | the registers and which frames count from the firmware and its documents; the rates, a storm's burst and the storm limit's kinds measured by RTLPlayground's users on real switches (`src/fabric/limits.h`); how much a port that drops lets in at once, and that it doesn't learn the source of what it drops, but does of what a storm limit drops, measured on an RTL8372, whose registers hold those amounts | Pause frames, by which a port set to flow control slows the other end down: here it drops, too. What is to go out over the rate waits on an RTL8372; here it is dropped. In both cases a quarter of a second's worth gets through at once, or TCP wouldn't come near the rate. A port that drops lets 64 KB in at once, as an RTL8372 does, but over 100 Mbit/s 5 ms at the rate, since Open vSwitch fills a meter only once a millisecond. After that it takes in each frame there is room for, where an RTL8372 waits until there is room for 32 KB. A frame's check sequence isn't counted, so up to 7 % more gets through. A storm's burst is 10 ms at the rate or more. The CPU's own frames always go out |
| Port mirroring: which frames the mirror port gets, each once, and with which VLAN tag | measured, RTL8372, with 415 frames (`src/sys/mirror.h`), and how many copies at once a limit on what the mirror port sends out lets through | The CPU's port as the mirror port, or as a copied one, for which the firmware has no command |
| Loop detection | the probe and the registers measured, RTL8373 (`src/sys/rldp.h`) | Where another switch's probe goes while detection is on: without a VLAN tag to every port of its VLAN here, with one to the CPU alone; with `--nic` and in test control nowhere. An RTL8372 sends both on to the other ports that send probes of their own, and to no others |
| A port's counters: its frames and bytes, with `--ofp` and `--nic`, from 0 after a chip reset. It has 52, and the next port's follow | measured, RTL8372 (`src/sys/tables.h`) | Which frames were unicast, multicast or broadcast, how long they were, errors and drops: all of these read 0 |
| The CPU's port: ring, CPU tag, DMA, interrupt | from the firmware's driver (`src/sys/nic.h`) | How much the ring holds, the reason in the CPU tag (0 here), whether the chip fills in UDP checksums. The chip marks a received packet whose TCP or UDP checksum is wrong (bit 2 of byte 1 of its descriptor, by RTLPlayground's `9984649`), and the firmware drops it; here none is marked, so the firmware answers it |
| A change of any of these while frames pass | from the firmware: it writes a register or an entry at a time | With `--ofp`, all that has changed reaches Open vSwitch in one step, a moment after the firmware wrote it. If Open vSwitch connects anew, nothing is limited until it has the rules again |

## Around the chip

| Part | How sure | Not modelled, or open |
|---|---|---|
| Links: a copper port is up at the best speed and duplex that it and its cable's other end offer, and down at both ends if they have nothing in common or the firmware has the port switched off | measured, RTL8372, by RTLPlayground's users, and at half duplex as well (`negotiate()`, `src/sys/system.cpp`) | The 2 to 4 seconds a real link takes to come up, and the 0.4 seconds after which an RTL8372 notices that a copper link at 2.5G is gone; a forced speed, with negotiation off, which only the firmware's cable test uses; errors, anything analog |
| The other end of a cable offers all speeds up to the one it is given (`--link`; 1G without) at both duplexes, or at half only, as a hub (`100m-half`). In an SFP cage it has that speed alone, or without one the speed that the module is made for | assumed | Pause and EEE, which it never offers |
| ... unless it is a port of another simulated switch, which says itself what it offers, and again whenever its firmware changes that (`--cable`, `src/net/cable.h`; `tools/rtlswitch.py --topo` sets it) | each port's own offer is as in the other rows | Of a copper module in an SFP cage it is assumed that it offers all up to the speed it is made for, and that it gives the port no link while it has none itself. Two switch VMs on one cable don't tell each other anything: each sees an other end as above |
| What a copper port's PHY says: its offer, the other end's, the link, its speed and duplex | Linux's driver and the firmware read it alike, and it fits what users of real switches have posted | Master, pause and crossover read 0 there |
| Links: an SFP cage's port is up with a module in the cage and its SerDes in a mode for the speed that the cable's other end has, and else down at both ends; the cage's LOS pin goes by the other end's light alone | measured, RTL8372, with a DAC from cage to cage: 1G, 2.5G and 10G (`offered()`, `src/sys/system.cpp`) | The 1 to 3 seconds such a link takes to come up; that a port at 10G takes 2.5G from the other end for a link, off and on, though nothing comes in |
| ... and it is down at its own end alone behind a module for copper, which has a PHY of its own and which rtlsim knows by its RJ45 connector, or with its MAC's link forced down (`0x6344`, and 4 on for each port): what is on it keeps its link then, and nothing passes | measured, RTL8372, with a 10G copper module and with a DAC (`ends_down()`) | A link forced up; whether a copper module follows the speed of the cable's other end, as some do |
| SFP cages: the pins, a module's EEPROM and readings | from the firmware | Writes to a module |
| The RTL8238B, a PoE controller: takes its firmware image | what the firmware expects of it (`src/sys/rtl8238b.h`) | Everything about power |
| An RTL8224, a second chip that has four of the copper ports on every board with an RTL8373 | not modelled: these ports work like the switch chip's own | Its way to the switch chip, SerDes 0: the four ports have their link whatever that is set to (`0x7b20`), also when it is off. Its reset pin, at which it forgets its settings |

## Settings that have no effect here

The firmware takes them, shows them and writes the chip's registers, and
frames go on as if they weren't there:

- **The longest frame, EEE.** An RTL8372 drops what is longer than a port's setting (`0x1250 + 0x100 * port`), without
  a word: bits 27:14 hold at 1 and 2.5 Gbit/s and bits 13:0 at 10 and 100 Mbit/s, with the check sequence. A frame
  with a VLAN tag may be 4 bytes longer, unless bit 28 is set.
- **Rate limits and storm control with `--nic` or `--control`:** there is no Open
  vSwitch to hold them.
- **Port mirroring with `--nic`,** which has a cable on one port only. With
  `--control`, only what the CPU sends and loop probes are copied, as nothing
  else goes from one port to another there.
- **How fast a link is:** a port's speed and duplex setting changes the link, and
  what the firmware shows, but frames pass at full speed, and in both directions
  at once, whatever the link says.

What a real switch still has to show, whatever passes here: its speed, its
timing under load, its links, and that an update is safe to flash
([tools/ci/README.md](../tools/ci/README.md), "Fidelity").
