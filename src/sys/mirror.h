// mirror.h - port mirroring: one port, the mirror port, gets a copy of what
// other ports receive or send.
//
// MIRROR_CTRL (0x6048) switches it on in bit 0 and has the mirror port in bits
// 4:1. MIRROR_CONF (0x604c) has a bit for each port whose received frames are
// copied, from bit 16 up, and one for each whose sent frames are, from bit 0
// (RTLPlayground's doc/mirroring.md).
//
// What the mirror port gets was measured on an RTL8372, with single frames
// between three ports, in 132 cases. It joins the ports that a frame goes out
// of, so it gets none twice:
// - if the frame goes there anyway, it looks as the mirror port sends it, with a
//   VLAN tag or without;
// - else, if it goes out of a port whose sent frames are copied, it looks as that
//   port sends it;
// - else, if it came in on a port whose received frames are copied, it looks as
//   it came in. That is so for what the chip drops or keeps for its CPU, too, and
//   on a port that STP blocks, but not for what the port's limit drops;
// - nothing gets there while STP has it blocking or learning, nor what came in on
//   itself, or on a port whose isolation mask leaves it out;
// - the CPU's own frames are copied like others that a port sends.
//
// Assumed: of two ports that send a frame, one with a tag and one without, the
// copy has none; a tag keeps its priority; a disabled mirror port gets nothing,
// either; what storm control drops isn't copied, nor are the chip's own loop
// probes; the mirror port's limit holds for copies; one in a trunk group gets
// nothing of what comes in on the group.
// Not modelled: the CPU's port as the mirror port, or as a copied one.
// RTLPlayground has no command for either.
#ifndef RTLSIM_MIRROR_H
#define RTLSIM_MIRROR_H

#include "sys/switch_core.h"
#include "sys/trunk.h"

struct mirror {
	static constexpr unsigned CPU_PORT = 9;
	int port = -1;			// the mirror port, or -1: there is nothing to copy, or it doesn't forward
	u16 in = 0, out = 0;		// the ports whose received frames are copied, and whose sent ones are

	explicit mirror(const switch_core &core)
	{
		u32 const ctrl = core.reg(0x6048), conf = core.reg(0x604c);
		unsigned const m = ctrl >> 1 & 0xf;
		u32 const others = ((1u << CPU_PORT) - 1) & ~(1u << m);
		if (!(ctrl & 1) || m >= CPU_PORT || !((conf >> 16 | conf) & others) || (core.reg(0x5310) >> (2 * m) & 3) != 3)	// MSTP_STATES
			return;
		port = int(m);
		in = conf >> 16 & others;
		out = conf & others;
	}

	// Whether the mirror port gets anything of what comes in on a port. The
	// CPU has no isolation mask here: its frames go where it says.
	bool from(const switch_core &core, unsigned p) const
	{
		return port >= 0 && !(trunk_ports(core, p) >> port & 1) && (p == CPU_PORT || core.reg(u16(0x50c0 + 4 * p)) >> port & 1);
	}

	// Whose form the copy has of a frame that came in on port p and goes out of
	// the ports `to` in the VLAN whose entry is `vlan`: a port's, as that one
	// sends it, or p's, as it came in. -1: there is no copy.
	int form(const switch_core &core, unsigned p, u16 to, u32 vlan) const
	{
		if (!from(core, p) || to >> port & 1)
			return -1;
		u16 const sent = to & out, untagged = sent & vlan >> 10;
		return sent ? __builtin_ctz(untagged ? untagged : sent) : in >> p & 1 ? int(p) : -1;
	}
};

#endif
