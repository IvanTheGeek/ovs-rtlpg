// trunk.h - the chip's trunk groups (link aggregation, LAG): up to four sets
// of ports, each of which acts as one link.
//
// TRK_MBR_CTRL (0x4f38 + 4 * group) has a group's members, bit n physical port
// n. A static group has all that the user names, with a cable or without; LACP
// has the firmware put a port in and take it out as it agrees with its partner.
// What is known of the chip is from RTLPlayground:
// - a frame that is switched to the group goes out of one member, which a hash
//   of the frame's addresses and ports picks, and none without a link
//   (doc/link_aggregation.md, its test with two switches and two cables);
// - one that came in on a member goes back out of none, or that test's two
//   cables would be a loop;
// - the CPU's frame to ports it names goes out of each of them, group or not
//   (commit 26afc57);
// - an address is learned on the member its frame came in on (commit 8b7306f),
//   and stays there when that member's link goes, as long as another has one:
//   the group's addresses go with its last link. A member without a link loses
//   its own as the firmware takes it out of the group, which RTLPlayground's
//   LACP does at once (both seen on an RTL8372);
// - all else is each port's own: its STP state, PVID, VLANs, isolation.
//
// The hash isn't the chip's. Here it is Open vSwitch's, of the MACs, the VLAN, the
// IP addresses and the TCP ports, the same in both directions, and what the
// firmware sets for a group (TRK_HASH_CTRL, 0x4f48 + 4 * group) isn't followed. An
// RTL8372 was seen to pick one of two members by the lowest bit of every half byte
// in the MACs, IP addresses and ports: by whether the number of ones is odd.
// Not known: whether a member that has a link keeps its addresses as it is taken
// out. Here it does.
// The frames that rtlsim switches by itself, the CPU's, take the lowest member.
#ifndef RTLSIM_TRUNK_H
#define RTLSIM_TRUNK_H

#include "sys/switch_core.h"

static constexpr u16 TRK_MBR_CTRL = 0x4f38;
static constexpr unsigned TRUNKS = 4;

static inline u16 trunk_members(const switch_core &core, unsigned group)
{
	return core.reg(u16(TRK_MBR_CTRL + 4 * group)) & 0x3ff;
}

// The group a port is in, or -1.
static inline int trunk_of(const switch_core &core, unsigned port)
{
	for (unsigned g = 0; g < TRUNKS; g++)
		if (trunk_members(core, g) >> port & 1)
			return int(g);
	return -1;
}

// A port and those that are one link with it.
static inline u16 trunk_ports(const switch_core &core, unsigned port)
{
	int const g = trunk_of(core, port);
	return g < 0 ? u16(1u << port) : trunk_members(core, unsigned(g));
}

// Of `ports`, those that a frame switched to them all goes out of: of each
// group the lowest.
static inline u16 trunk_pick(const switch_core &core, u16 ports)
{
	for (unsigned g = 0; g < TRUNKS; g++) {
		u16 const m = trunk_members(core, g) & ports;
		ports &= ~(m & (m - 1));
	}
	return ports;
}

#endif
