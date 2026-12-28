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
| Code banks | from the firmware (its image builder and loader) | The bank stack at SFR 0xbb: assumed |
| The flash chip: erase, program, page wrap, ids, a power cut at any step | its datasheet | |
| Flash times, with `--flash-timing` or `--control` | datasheet, and writes measured on an RTL8373 (`src/sys/flashctl.h`) | Without either option everything is at once |
| Banked code reads 0 while the flash is busy | measured, RTL8373 | |
| Values after a reset: port states, loop detection, the trap's port, LACP frames dropped, the longest frame | measured (`seed_chip()`, `src/sys/system.cpp`) | Every other register reads 0 until it is written |
| A reset before the switch is set up hangs the chip (`--early-reset-hang`) | measured, RTL8373 | Why it hangs isn't known; the end of the firmware's set-up stands in for it |

## Switching

| Part | How sure | Not modelled, or open |
|---|---|---|
| VLANs, PVIDs, accepted frame types, ingress filter, isolation | from the firmware | |
| The L2 table: layout, lookup, walk, flush, the count of each port's learned addresses; a port that loses its link forgets them | from the firmware; deletes and what a read leaves behind measured on an RTL8372 and an RTL8373, the counts and the lost link on an RTL8373 | Which addresses share a bucket (the hash isn't the chip's), the 64-entry overflow table, the register for the ageing time (300 s here, `--ageing`), a port's limit of learned addresses, which the firmware sets to the whole table |
| STP's port states: only a forwarding port passes frames | from the firmware; BPDUs on a blocked port measured, RTL8373 | The learning state learns nothing here |
| BPDUs, LACP, LLDP: passed on, kept for the CPU, or dropped | measured, RTL8373 (`src/sys/rma.h`) | Whether a trapped frame's source is learned (not here) |
| Link aggregation, static and LACP: a group's ports are one link | from the firmware's documents, with real switches (`src/sys/trunk.h`) | The hash that picks the port, so which cable a conversation takes, and the firmware's setting for it; whether the addresses learned on a port stay when its link goes and the group has others (here they go) |
| IGMP snooping and IPv4 multicast | measured, RTL8372 and RTL8373 ([igmp-multicast.md](igmp-multicast.md)) | The flood mask for unknown groups, the chip's router ports; IGMPv3 on a switch |
| Loop detection | the probe and the registers measured, RTL8373 (`src/sys/rldp.h`) | |
| A port's counters: its frames and bytes, with `--ofp` and `--nic`, from 0 after a chip reset | measured, RTL8372 (`src/sys/tables.h`) | Which frames were unicast, multicast or broadcast, how long they were, errors and drops: all of these read 0 |
| The CPU's port: ring, CPU tag, DMA, interrupt | from the firmware's driver (`src/sys/nic.h`) | How much the ring holds, the reason in the CPU tag (0 here), whether the chip fills in UDP checksums |

## Around the chip

| Part | How sure | Not modelled, or open |
|---|---|---|
| Links: a port is up at the speed it is given (`--link`, or its OVS port), and down at both ends while the firmware has it switched off | from the firmware; its cable test relies on the second | Negotiation, so a port's speed and duplex settings and what its other end offers; errors, anything analog |
| What a copper port's PHY says of its link: up, its speed, full duplex | Linux's driver and the firmware read it alike; an RTL8221B's readings fit | Negotiation, master, pause and crossover read 0 there; no link is half duplex |
| SFP cages: the pins, a module's EEPROM and readings | from the firmware | Writes to a module |
| The RTL8238B, a PoE controller: takes its firmware image | what the firmware expects of it (`src/sys/rtl8238b.h`) | Everything about power |

## Settings that have no effect here

The firmware takes them, shows them and writes the chip's registers, and
frames go on as if they weren't there:

- **A port's speed and duplex:** the link stays as it was, at its cable's
  speed and full duplex, and the firmware shows it so.
- **Mirroring, storm control, rate limits, the longest frame, EEE.**

What a real switch still has to show, whatever passes here: its speed, its
timing under load, its links, and that an update is safe to flash
([tools/ci/README.md](../tools/ci/README.md), "Fidelity").
