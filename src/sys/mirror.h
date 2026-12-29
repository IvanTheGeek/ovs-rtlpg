// mirror.h - port mirroring: one port, the mirror port, gets a copy of what
// other ports receive or send.
//
// MIRROR_CTRL (0x6048) switches it on in bit 0 and has the mirror port in bits
// 4:1. MIRROR_CONF (0x604c) has a bit for each port whose received frames are
// copied, from bit 16 up, and one for each whose sent frames are, from bit 0
// (RTLPlayground's doc/mirroring.md).
//
// What the mirror port gets was measured on an RTL8372, with single frames
// between three or four ports, in 415 cases. It joins the ports that a frame
// goes out of, so it gets none twice:
// - if the frame goes there anyway, it looks as the mirror port sends it, with a
//   VLAN tag or without;
// - else, if it goes out of ports whose sent frames are copied, it looks as the
//   lowest of them sends it, by the chip's numbers, not those on the case;
// - else, if it came in on a port whose received frames are copied, it looks as
//   it came in. That is so for what the chip drops or keeps for its CPU, too, and
//   on a port that STP blocks, but not for what the port's limit or storm control
//   drops;
// - nothing gets there unless STP has it forwarding, nor what came in on itself,
//   or on a port whose isolation mask leaves it out. What came in on another port
//   of its trunk group does;
// - the CPU's own frames are copied like others that a port sends, but not the
//   chip's loop probes;
// - a tag keeps its priority, and the mirror port's limit holds for copies, of
//   which fewer can wait there than of its other frames (fabric/limits.h).
//
// Assumed: what comes in on another port of its group, and a copied port sends
// on, is copied as well. Measured was what is copied as it comes in there.
// Not modelled: the CPU's port as the mirror port, or as a copied one.
// RTLPlayground has no command for either.
#ifndef RTLSIM_MIRROR_H
#define RTLSIM_MIRROR_H

#include "sys/switch_core.h"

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
		return port >= 0 && int(p) != port && (p == CPU_PORT || core.reg(u16(0x50c0 + 4 * p)) >> port & 1);
	}

	// Whose form the copy has of a frame that came in on port p and goes out of
	// the ports `to`: a port's, as that one sends it, or p's, as it came in.
	// -1: there is no copy.
	int form(const switch_core &core, unsigned p, u16 to) const
	{
		if (!from(core, p) || to >> port & 1)
			return -1;
		u16 const sent = to & out;
		return sent ? __builtin_ctz(sent) : in >> p & 1 ? int(p) : -1;
	}
};

#endif
