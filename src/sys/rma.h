// rma.h - the reserved multicast addresses the chip has an action for. What is
// sent to 01:80:c2:00:00:0x is for the switch at the other end of the cable,
// not for the hosts behind it: spanning tree's BPDUs, LACP, LLDP.
//
// Each has a register, RTLPlayground's RTL837X_RMA*_CONF, with its action in
// bits 5:4: 00 forward (as any other multicast), 01 trap, 10 drop, 11 forward,
// but not to the CPU. LACP's is drop after a reset. A trap delivers to the port
// that EXT_CPU_CTRL (0x6724) names, 0xf after a reset; while that isn't the
// CPU's port, a trapped frame is dropped.
//
// Trap and drop come before all else that the chip does with a frame: the
// port's state, its accepted frame types, the VLANs. So the CPU gets a trapped
// frame, and nobody else does, also from a port that isn't forwarding or takes
// tagged frames only; and it gets it as it came in, without the 802.1Q tag
// that other frames get. A forwarded frame has to pass all that, but for a
// BPDU: it reaches the CPU from a port that isn't forwarding, too
// (fabric/compiler.cpp).
//
// The chip learns a frame's source whatever the action is, but only of what the
// port would take in anyway: not while it is blocked, and not of a frame that the
// trap alone lets in, by its tag or its VLAN. A tag with VLAN number 0 counts as
// none. All measured on an RTL8372.
//
// The rest is from RTLPlayground's doc/stp.md and doc/l2.md, and from doc/lacp.md
// and doc/link_aggregation.md as they came with its commit 5668618; most of it
// was measured there on an RTL8373. Not known: the reason in a trapped frame's
// CPU tag (here 0). Action 11 is forward here; no firmware sets it.
#ifndef RTLSIM_RMA_H
#define RTLSIM_RMA_H

#include "sys/switch_core.h"

#include <cstring>

enum class rma : u8 { FORWARD, TRAP, DROP };

struct reserved_mac {
	u8 last;		// 01:80:c2:00:00:<last>
	u16 reg;		// its action
};

static constexpr reserved_mac RESERVED_MACS[] = {
	{0x00, 0x4ecc},		// BPDUs
	{0x02, 0x4ed4},		// slow protocols: LACP
	{0x0e, 0x4ee8},		// LLDP
};

static inline rma rma_action(const switch_core &core, const reserved_mac &r)
{
	switch (core.reg(r.reg) >> 4 & 3) {
	case 1: return (core.reg(0x6724) & 0xf) == 9 ? rma::TRAP : rma::DROP;
	case 2: return rma::DROP;
	default: return rma::FORWARD;
	}
}

// What becomes of a frame, for the ways to the CPU that go around the fabric's
// flows. FORWARD: the ordinary rules decide.
static inline rma rma_fate(const switch_core &core, const u8 *frame, size_t len)
{
	static const u8 group[5] = { 0x01, 0x80, 0xc2, 0x00, 0x00 };
	for (auto &r : RESERVED_MACS)
		if (len >= 14 && !memcmp(frame, group, 5) && frame[5] == r.last)
			return rma_action(core, r);
	return rma::FORWARD;
}

#endif
