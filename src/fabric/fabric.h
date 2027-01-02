// fabric.h - the switch core reproduced on an OVS bridge: keeps the bridge's
// flows compiled from the chip's state (fabric/compiler.h), and does in the
// chip model what the hardware does for the flows: learning into the L2
// table, ageing it out, and the CPU's own frames.
//
// - Recompiles when the VLAN or L2 table changes, or a register the compiler
//   reads does, and hands the set to the controller, which installs the
//   difference.
// - A packet-in from the learn table is a frame from an unknown source, or
//   from an address that has moved (switch_tables::learn()): its (VID, MAC) is
//   learned on its ingress port, once that has a link. Any other packet-in is
//   for the CPU port's NIC.
// - A learned entry's flow that idles out ages the entry out. Neither
//   recompiles by itself: update(), after each poll, does it once for all.
// - The RLDP engine (loop detection: sys/rldp.h), its probes sent by
//   packet-out, so a port the firmware blocked still sends them.
#ifndef RTLSIM_FABRIC_H
#define RTLSIM_FABRIC_H

#include <array>
#include <chrono>
#include <map>
#include <optional>

#include "fabric/compiler.h"
#include "net/openflow.h"
#include "sys/system.h"
#include "sys/rldp.h"

class fabric
{
public:
	fabric(rtl837x_system &sys, of_controller &of, const fabric_config &cfg = {});
	// Recompile if anything changed: at once, but 5 ms later when it is only that
	// an address moves again that did so before. A loop brings it back within
	// microseconds, and then no flow changes. And a broadcast storm, with moves all
	// the time, leaves the firmware its time.
	void update();
	void tick();		// from the main loop: the RLDP engine, and what came in before its link
	bool trace = false;
	u64 learned = 0, aged = 0, compiles = 0;

private:
	std::vector<u32> inputs() const;

	// A frame from an unknown source on a port without a link. OVS tells of a
	// link after the first frame that it brings: 1 ms or up to 16 on a busy
	// machine, and up to 862 when the kernel had much else to do with network
	// interfaces. So the address is kept for 10 s, and learned once the link is
	// there. Or the link just went, and OVS still had the frame, for 40 ms at
	// most on a busy machine. What comes within 100 ms of that is kept for 250 ms
	// only, in case that the cable is back at once.
	// While another port of its trunk group has a link, it is learned at once:
	// what the port had learned would have stayed. And once a later frame from
	// that address came in, on whichever port, this one counts no more.
	struct early {
		unsigned port;
		u16 vid;
		std::array<u8, 6> mac;
		auto operator<=>(const early &) const = default;
	};
	void learn(const early &e);
	std::map<early, std::chrono::steady_clock::time_point> m_early;	// kept until when

	rtl837x_system &m_sys;
	of_controller &m_of;
	fabric_config m_cfg;
	std::vector<u32> m_last;
	u64 m_version = ~0ull, m_moves = 0;
	std::optional<std::chrono::steady_clock::time_point> m_waits;	// an address that moves again, until when
	rldp_engine m_rldp;
	of_controller::port_count m_counts[10];		// the switch's, the last time
	u16 m_counted = 0;				// ports with a last time
};

#endif
