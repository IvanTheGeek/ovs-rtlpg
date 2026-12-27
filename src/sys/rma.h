// rma.h - the reserved multicast addresses the chip has an action for. What is
// sent to 01:80:c2:00:00:0x is for the switch at the other end of the cable,
// not for the hosts behind it: spanning tree's BPDUs, LACP, LLDP.
//
// Each has a register, RTLPlayground's RTL837X_RMA*_CONF, with its action in
// bits 5:4: 00 forward (as any other multicast), 01 trap, 10 drop. A trap
// delivers to the port that EXT_CPU_CTRL (0x6724) names, 0xf after a reset;
// while that isn't the CPU's port, a trapped frame is dropped. The CPU alone
// gets a trapped frame, whatever the VLANs, the port's PVID and its accepted
// frame types say, and gets it as it came in, without the 802.1Q tag that
// other frames get. On a port that isn't forwarding BPDUs still come in,
// LACP's frames don't. This is from RTLPlayground's doc/stp.md, doc/lacp.md
// and doc/l2.md, most of it measured there on an RTL8373.
//
// Not measured: LLDP on a port that isn't forwarding (here as LACP), action 11
// (here forward), the reason in a trapped frame's CPU tag (here 0), and
// whether the chip learns a frame's source (here a trapped one's, as with any
// other frame, and not a dropped one's).
#ifndef RTLSIM_RMA_H
#define RTLSIM_RMA_H

#include "sys/switch_core.h"

#include <cstring>

enum class rma : u8 { FORWARD, TRAP, DROP };

struct reserved_mac {
	u8 last;		// 01:80:c2:00:00:<last>
	u16 reg;		// its action
	bool blocked_too;	// comes in on a port that isn't forwarding
};

static constexpr reserved_mac RESERVED_MACS[] = {
	{0x00, 0x4ecc, true},	// BPDUs
	{0x02, 0x4ed4, false},	// slow protocols: LACP
	{0x0e, 0x4ee8, false},	// LLDP
};

static inline rma rma_action(const switch_core &core, const reserved_mac &r)
{
	switch (core.reg(r.reg) >> 4 & 3) {
	case 1: return (core.reg(0x6724) & 0xf) == 9 ? rma::TRAP : rma::DROP;
	case 2: return rma::DROP;
	default: return rma::FORWARD;
	}
}

// What becomes of a frame that came in on `port`, for the ways to the CPU that
// go around the fabric's flows. FORWARD: the ordinary rules decide.
static inline rma rma_fate(const switch_core &core, unsigned port, const u8 *frame, size_t len)
{
	static const u8 group[5] = { 0x01, 0x80, 0xc2, 0x00, 0x00 };
	for (auto &r : RESERVED_MACS)
		if (len >= 14 && !memcmp(frame, group, 5) && frame[5] == r.last)
			return r.blocked_too || (core.reg(0x5310) >> (2 * port) & 3) == 3 ? rma_action(core, r) : rma::DROP;	// MSTP_STATES
	return rma::FORWARD;
}

#endif
