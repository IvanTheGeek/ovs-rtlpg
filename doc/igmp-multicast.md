# IGMP snooping / multicast in rtlsim

Goal: model enough of the RTL837x multicast path that IGMP snooping (and
RTLPlayground PR #904's forwarding behaviour) is observable on the virtual
fabric — a crafted IGMP exchange across two cabled switches forwards queries,
tracks a querier port, and prunes a multicast stream to its members.

That is built: the IGMP trap, the group entries, by IP or by MAC, and what a
port does with an unknown group. rtlpg-tests's `net/test_igmp.py` holds it to
what real switches did, and `net/test_igmp_gaps.py` compares the firmware's
snooping with a Linux bridge's. Not modelled: the chip's flood masks, by which
its CPU gets less than rtlsim's, its own router-port mask, and a frame whose MAC
address isn't its group's (all below). Not tested yet: snooping across two
switches.

## What the firmware actually does (findings)

- **It uses L3 multicast, not L2.** `rtl837x_igmp.c` defines `IPMC_USES_L3MC`
  unconditionally, so multicast forwarding is keyed on **(source IP, dest IP)**
  with a port mask, not on the group MAC. The other way, L2MC entries by
  group MAC while `LUT_IPMC_HASH` is clear, is modelled too.

- **L3MC entries live in the ordinary L2 table (TBL type 4).** `entry_to_l3mc()`
  fills `TBL_DATA_IN_A/B/C` and commits with `TBL_CTRL` type `TBL_L2_UNICAST`
  (4) — the same table as unicast — but with a different word layout and a
  different valid bit.

- **Word layout of an L3MC entry** (from `entry_to_l3mc`, bytes MSB-first):
  - `A` = SIP[0..3]  (source IP; `0.0.0.0` = any-source, i.e. `(*,G)`)
  - `B` = `B0<<24 | dip[1]<<16 | dip[2]<<8 | dip[3]`, where
    `B0 = ((pmask & 3) << 6) | (dip[0] & 0xf) | 0x10`
    - `B[31:30]` = `pmask[1:0]`
    - `B[28]`    = **L3MC valid** (`0x10`) — *not* bit 29, which is the L2
      valid bit
    - `B[27:24]` = `dip[0] & 0xf` (low nibble; the full octet is `0xE0 | nibble`
      because IPv4 multicast is 224–239)
    - `B[23:0]`  = dip[1..3]
  - `C` = `0 | (igmp_asic & 1)<<16 | igmp_index<<8 | (pmask >> 2)`
    - `C[7:0]` = `pmask >> 2`
  - So the 10-bit **member mask** = `((B >> 30) & 3) | ((C & 0xff) << 2)`, and
    **DIP** = `{ 0xE0 | (B>>24 & 0xf), B>>16 & 0xff, B>>8 & 0xff, B & 0xff }`.

## Measured on silicon (2026-11-16)

rtlpg-tests's `net/hardware/mc_oracle.py` on switch-bench (RTL8372) and moker81
(RTL8373), both on the pre-#904 IGMP code; rtlpg-tests's `net/test_igmp.py` holds
rtlsim to the same table. What it showed, and what the model does about it:

- **Snooping prunes.** After a member's IGMPv2 report, a group stream reaches
  the members only; after the last leave it reaches nobody. The report itself
  is not forwarded (the pre-#904 handler sends nothing on).
- **Unregistered groups drop** with `igmp on` (`IPV4_PORT_MC_LM_ACT` = 01 per
  port), **except 224.0.0.0/24**, which still floods. Modelled as table 2
  flows: per ingress port `nw_dst=224.0.0.0/4` drop (prio 110), and
  224.0.0.0/24 to the flood table above it (115).
- **Lookup-miss actions, all four measured** (switch-bench, 2026-11-17, poking
  `IPV4_PORT_MC_LM_ACT` per ingress port and streaming an unregistered group):
  00 **flood** goes to **exactly `IPV4_UNKN_MC_FLD_PMSK`** (set it to one port
  and only that port floods; to a pair and only those); 01 **drop** → nothing;
  10 **trap** → the CPU, nothing on the front ports; 11 **router** → only the
  `IGMP_ROUTER_PORT` mask. The firmware uses 01 (drop) under `igmp on` and
  bypasses this machinery entirely under `igmp off` (LUT_IPMC_HASH clear → plain
  L2 flood), so flood-to-mask (00) and router (11) are firmware-unreachable and
  left unmodelled; the sim models the firmware-used drop (and trap via
  CONTROLLER). The firmware's `UNKN_MC_FLD_PMSK` has all front ports, so for
  these the sim's flood-to-all for action 00 makes no difference. For the CPU it
  does (2027-01-02, below).
- **A trapped IGMP frame keeps its ingress tagging.** An untagged report reaches
  the CPU with no 802.1Q tag; a VID 1 or priority-tagged one keeps a tag, and
  the pre-#904 handler (which reads the EtherType right after the CPU tag)
  ignores it. Every other frame to the CPU gets the tag. Modelled: table 0
  marks an untagged arrival (metadata bit 10), the trap flow for those pops
  the tag first (prio 151), and the NIC takes an untagged packet-in as it is,
  with only the CPU tag and no VLAN check.
- **L3MC table access.** A key lookup (method 0) finds the entry, at a hash
  index; index reads with methods 1 and 2 return it; the next-valid walk
  (method 3, the `l2` command) skips L3MC entries. The index comes from the
  group and the source as an address's does from its VLAN and MAC
  (`l2_bucket()`, `src/sys/tables.cpp`). Two groups were looked up on an
  RTL8372, and both are where that puts them: 239.83.75.2 at `0x25c`, and
  239.83.75.1, whose row of four had addresses in it, at `0x1005`, one of the
  64 more places. A lookup is exact-key:
  (S,G) misses when only (*,G) exists, though a stream from S still forwards
  by (*,G). On a miss DATA_OUT A/B hold the key. All modelled in
  `switch_tables` (the method-0 path used to decode the key as a MAC and never
  found an L3MC entry).
- **Forwarding is (\*,G)-only.** With both a (\*,G) and an (S,G) entry for a
  group in the table, a stream whose source matches the (S,G) entry still
  forwards to the (\*,G) members, not the (S,G) ones (switch-bench, 2026-11-17,
  tools/mcprobe-style poke of both entries + stream on three ports). So the
  forwarding lookup keys on (SIP=0, DIP); an (S,G) entry sits in the table but
  never forwards. The firmware only programs SIP=0, so this matches it. The
  compiler skips SIP!=0 entries for the forwarding flow (was speculatively
  giving them priority). Confirmed identical on rtlsim (veths) after the fix.
- **IPMC forwarding is VLAN-scoped** (open problem 3, resolved). The L3MC entry
  has no VLAN field, but forwarding intersects the member mask with the ingress
  VLAN's membership: with the sender and one member in VLAN 2 and another member
  in VLAN 1, and both members in the mask, a stream reaches only the VLAN-2
  member - the VLAN-1 member gets nothing, exactly like the flood baseline
  (switch-bench, 2026-11-17). The compiler already emits the forwarding flow
  per VLAN with `member(vl, p)`, so the sim matches; confirmed on rtlsim (veths).
- #904's forwarding was measured on the 8x (RTL8373), 2026-12-02: with no
  querier known it clears `LUT_IPMC_HASH`, and every group floods, a joined
  one too (`mc_oracle.py`, `SILICON`). Not measured yet: IGMPv3.

## Measured on silicon (2027-01-02)

An RTL8372 with RTLPlayground's firmware, a computer each on ports 1, 2 and 3,
and frames that came in at port 2. A router was known there, and port 1 had
joined 239.83.75.5. What the CPU got is by the chip's own counters, of 200
frames each; where one row has several kinds, that was counted for one or two of
them, and the MAC address that nobody has came without an IP packet there.

| IPv4 to | with the MAC address | `igmp on` | `igmp off` | the CPU |
|---|---|---|---|---|
| 224.0.0.251 | its own | ports 1 and 3 | ports 1 and 3 | none |
| the group of port 1 | its own | port 1 | ports 1 and 3 | none |
| a group that nobody has | its own | nowhere | ports 1 and 3 | none |
| any of these | another group's, or the broadcast one | ports 1 and 3 | ports 1 and 3 | all |
| any of these | one that nobody has | ports 1 and 3 | ports 1 and 3 | all |
| any of these | of the computer at port 3 | port 3 | port 3 | none |
| any of these | the switch's own | no port | no port | all |

- **A frame is a multicast by IP only if its two addresses belong together:** the
  MAC address is 01:00:5e and the low 23 bits of the IP address. If not, the chip
  goes by the MAC address alone. The flows go by the IP address for any frame, so
  with `--ofp` one for a single computer that carries a group's address goes to
  the group instead. With `--nic` and in test control it goes by the MAC address.
- **The flood masks say what the CPU gets.** There is one for each kind: an
  address that nobody has (`0x5360`), a group by its MAC address (`0x5364`), one
  by IPv4 (`0x5368`) and one by IPv6 (`0x536c`), and the broadcasts (`0x5370`).
  The firmware sets the two in the middle to all front ports and leaves out the
  CPU, bit 9; the others were at 0x3ff, all ports and the CPU. So the CPU gets
  no IPv4 multicast but the IGMP that is trapped for it, and of IPv6 it got none
  of 200 frames to ff02::fb. rtlsim keeps these registers and doesn't use them:
  its CPU gets every frame that floods in its VLAN.
- **224.0.0.0/24 floods by the same mask,** whatever `IPV4_PORT_MC_LM_ACT` says.

## The oracle for correct snooping: a Linux bridge (2026-11-16)

Silicon says what the chip does with a register state; it can't say whether
the firmware's snooping decisions are right. For that the reference is the
Linux bridge's IGMP snooping (RFC 4541): rtlpg-tests's `net/test_igmp.py IMAGE
--oracle linux` runs `mc_oracle.run_router` on a bridge in a netns
(`net/linux_bridge.py`), then on the firmware in rtlsim, on the same
four veths, and fails every step where the firmware differs. The scenario has
a sender S, members M and O that behave as IGMPv2 hosts (`mc_oracle.Host`:
they answer queries), and a multicast router / querier R that sends a general
query and, after a leave, the two group-specific queries RFC 2236 asks for;
at the end M vanishes without a leave. The membership interval is shortened
to 30 s so ageing is seen.

What Linux does (default bridge settings, mcast_snooping 1, not a querier):
- until it has seen a querier and the query's response time has passed, it
  floods all multicast (so no host misses a group nobody can refresh);
- then: unregistered groups and a group's stream also go to the router port;
  reports go only to the router port; 224.0.0.x floods;
- a leave prunes the port only after the querier's group-specific queries go
  unanswered; a general query is answered and the membership kept;
- a membership nobody refreshes ages out after the membership interval.

RTLPlayground #904 (e963975) against it - its control plane matches (queries
flooded, reports and re-reports only to the querier port, GSQs flooded). The
differences:
1. **The router port gets no multicast data**: neither a group's stream nor
   unregistered groups (RFC 4541 2.1.2: they must also go to router ports).
   Matters for routed multicast (a router behind the querier port).
2. **No ageing**: a member that vanishes keeps its group forever.
3. **Immediate leave**: the port is pruned on the leave itself, not after the
   querier's last-member queries (fast leave) - wrong for two hosts behind one
   port. (Linux floods the leave, to 224.0.0.2; #904 sends it to the router
   port only, which RFC 4541 prefers - not counted against #904.)
4. **No flooding before a querier is known** - a Linux policy, not required by
   RFC 4541.
Pre-#904 firmware fails the control plane too (forwards no IGMP at all).

## The registers, and the flows they become

| reg | addr | meaning | here |
|---|---|---|---|
| `RTL837X_IGMP_PORT_CFG` | 0x52a0 + 4*p | per port: `IGMP_PROTOCOL_ENABLE`, `IGMP_FLOOD` vs `IGMP_TRAP` | once any port traps, IGMP goes to the CPU |
| `RTL837X_IPV4_PORT_MC_LM_ACT` | 0x4f78 | per port, 2 bits: what an unknown group does | flood, drop and trap; "to the router ports" floods |
| `RTL837X_L2_CTRL` bit `LUT_IPMC_HASH` | 0x5350 | groups looked up by IP, else by MAC | yes |
| `RTL837X_IGMP_ROUTER_PORT` | 0x529c | static router-port mask | stored only |
| `RTL837X_IGMP_TRAP_CFG` | 0x50bc | trap config | stored only |
| `RTL837X_IPV4_UNKN_MC_FLD_PMSK` | 0x5368 | flood mask for unknown IPv4 MC | stored only: a flood goes to the VLAN's members, and so to the CPU, too |
| `RTL837X_IPV6_UNKN_MC_FLD_PMSK` | 0x536c | the same for IPv6 | as above |

The flows are in table 2 (`src/fabric/compiler.cpp`), above the unicast ones:

1. **The IGMP trap** (priority 150, 151): IP protocol 2 goes to the CPU, with
   its ingress port, and tagged or not as it came in. The firmware's handler
   sends the forwarded copies itself. Table 0 lets it through from a port that
   isn't forwarding, too (251, 252), if the port would take the frame in
   otherwise: an RTL8372's CPU got all 48 reports each from a disabled, a
   blocking and a learning port (2026-12-30), and none, from a forwarding one,
   whose tag the port doesn't take. Dropping them is up to the firmware.
2. **A snooped group** (120): for each entry and VLAN, the group's address goes
   to the entry's members that are in the VLAN, tagged or untagged as the VLAN
   has them. A port that isn't forwarding gets nothing, as everywhere.
3. **An unknown group** (110, for each ingress port): dropped or trapped, as the
   port says; 224.0.0.0/24 floods all the same (115).

Not silicon-timing-faithful, like the rest of rtlsim — it models *what* the
firmware programs the ASIC to forward, so the snooping decisions (PR #904) are
testable end to end even though the ASIC's own IGMP offload is not.
