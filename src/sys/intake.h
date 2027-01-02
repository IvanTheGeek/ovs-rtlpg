// intake.h - what becomes of a frame that comes in on a port, for the two ways
// in that go around the fabric's flows: --nic, and test control's nic inject.
//
// The flows decide that for what Open vSwitch hands over, and this is the same
// for one frame and the CPU alone (fabric/compiler.cpp has the reasons, and
// what was measured; tests/chip/test_intake.py has both decide on thousands of
// frames):
//
// - A port takes in the frames that its accepted types allow (0x4e10: with a
//   VLAN tag, without one, or both), and with VLAN filtering on (0x4e14,
//   0x4e18) only those of its own VLANs. A tag with VLAN number 0 counts as none.
// - The source of what it takes in is learned while the port is forwarding or
//   learning (MSTP_STATES, 0x5310).
// - The CPU gets what the chip traps for it (sys/rma.h) from any port, and so a
//   BPDU from one that isn't forwarding. It gets the IGMP that a port traps and
//   takes in, whatever the port's state.
// - Of all else it gets what a forwarding port takes in, if that port may send
//   to the CPU (0x50c0), and the L2 table doesn't have the frame go elsewhere:
//   to an address at another port, or to a group of which the CPU is no member.
//   Last, the frame's VLAN has to have the CPU in it (cpu_nic::receive()).
// - While loop detection is on, a loop probe is the chip's own (sys/rldp.h):
//   the CPU doesn't get it, and its source isn't learned.
#ifndef RTLSIM_INTAKE_H
#define RTLSIM_INTAKE_H

#include "sys/switch_core.h"
#include "sys/tables.h"

struct intake {
	u16 vid = 0;		// the frame's VLAN
	bool learn = false;	// its source is learned there
	bool cpu = false;	// it is for the CPU
	bool as_is = false;	// ... as it came in: no 802.1Q tag is put in, and its VLAN doesn't matter
};

// The frame has 60 bytes at least, as on a cable
intake take_in(const switch_core &core, const switch_tables &tables, unsigned port, const u8 *frame);

#endif
