// compiler.h - the switch core's forwarding state, as an OVS flow set.
//
// A pure function of the register file, the VLAN and L2 tables and the
// board's ports (DESIGN.md "Compiler"). Tables:
//   0 classify: per ingress port, its accepted frame types (RTL837x_REG_INGRESS
//     0x4e10, 2 bits a port: 0 all, 1 tagged only, 2 untagged only), its PVID
//     for untagged and priority-tagged frames (pushed as a tag), the ingress
//     VLAN filter (VLAN_PORT_IGR_FLTR 0x4e18 bit per port, with VLAN_CTRL
//     0x4e14 bit 2): a tagged frame only for VLANs the port is a member of.
//     The port's isolation mask (PORT_ISOLATION 0x50c0 + 4 * port: where its
//     frames may go) goes into metadata. Before all that: a frame to a reserved
//     multicast address that the chip is to trap is copied to the controller,
//     and one that it is to trap or drop goes on only for its source to be
//     learned (sys/rma.h), which a bit of metadata says; and a port that isn't
//     forwarding (MSTP_STATES 0x5310) takes in BPDUs only, and IGMP while the
//     chip is to trap that, but while it is learning, all goes on in that same
//     way. A port that is down while what is on it keeps its link (sys/system.h,
//     ends_down()) takes nothing in. A port in a trunk group (sys/trunk.h) has the
//     group in metadata, too, and may not send to it.
//   1 learn: a frame whose (VID, source MAC) the L2 table has on its ingress
//     port goes on; any other is also copied to the controller, which learns
//     it into the L2 table. A dynamic entry's flow has the ageing time as
//     idle timeout, and its removal ages the entry out. An entry on a port of
//     a trunk group is known on the whole group.
//   2 L2: a frame with that bit goes no further; a known unicast destination
//     goes to its port if the isolation mask allows it, else nowhere; the CPU's
//     entries go to the controller.
//   3 flood: everything else goes to the VLAN's members the isolation mask
//     allows, tagged first, then with the tag popped to the untagged ones
//     (the VLAN entry's untag mask). The CPU's copy goes to the controller.
// Wherever a frame goes to a trunk group, OVS picks one of its ports.
// A limit (fabric/limits.h) is a flow with a meter in a table of its own. The
// other tables look there, by a resubmit, only where some port has such a limit:
//   4 what a port takes in: before all else in table 0, but for what is trapped
//     there; some kinds of frames have a flow without a meter;
//   5 storm control of what floods: before table 3 sends anything out;
//   6 storm control of multicast to a group in the L2 table: the same in table 2;
//   7 what a port sends out: for each output on its own;
//   8 the output for the port that OVS picked of a trunk group, when a port of
//     the group has a limit in table 7.
// Port mirroring (sys/mirror.h) goes the same way. A flow in table 0 has all the
// others work on the frame first, and then looks into
//   9 the mirror port's copy, if one is wanted and the mirror port hasn't got the
//     frame. Which of the two is so is noted in table 8, for the mirror port and
//     for those whose sent frames are copied. With a limit on what the mirror
//     port sends out, a copy passes a meter for copies here, and then that limit.
// The frame keeps an 802.1Q tag from table 0 on; the CPU gets it tagged, as
// the chip's CPU tag carries the VLAN, but a trapped one as it came in.
// OpenFlow port numbers are physical port + 1; the CPU is port 9, the
// controller.
#ifndef RTLSIM_COMPILER_H
#define RTLSIM_COMPILER_H

#include "fabric/flow.h"
#include "sys/board.h"
#include "sys/switch_core.h"
#include "sys/tables.h"

#include <vector>

struct fabric_config {
	u16 ageing_s = 300;		// L2 ageing time
	u16 cabled = 0;			// the ports that aren't Open vSwitch's (--nic), whose addresses age elsewhere (sys/tables.h)
	u16 later = 0;			// ports that are forwarding, and only learning in the flows yet (fabric.h): bit n physical port n
};

enum : u8 {
	TABLE_CLASSIFY = 0, TABLE_LEARN = 1, TABLE_L2 = 2, TABLE_FLOOD = 3,
	TABLE_LIMIT_IN = 4, TABLE_STORM = 5, TABLE_STORM_GROUP = 6, TABLE_LIMIT_OUT = 7, TABLE_PICKED = 8, TABLE_MIRROR = 9,
};

// links: the ports that have one, bit n physical port n
// deaf: ... and those that are down while what is on them keeps its link (sys/system.h)
std::vector<flow> compile_flows(const switch_core &core, const switch_tables &tables, const board &b, u16 links, u16 deaf,
				const fabric_config &cfg = {});

// The flow set, its meters first, one a line, in a stable order.
std::string flows_text(const std::vector<flow> &flows);

#endif
