// fabric.h - the switch core reproduced on an OVS bridge: keeps the bridge's
// flows compiled from the chip's state (fabric/compiler.h), and does in the
// chip model what the hardware does for the flows: learning into the L2
// table, ageing it out, and the CPU's own frames.
//
// - Recompiles when the VLAN or L2 table changes, or a register the compiler
//   reads does, and hands the set to the controller, which installs the
//   difference.
// - A packet-in from the learn table is a frame from an unknown source: its
//   (VID, MAC) is learned on its ingress port, unless the firmware has shut that
//   meanwhile. Any other packet-in is for the CPU port's NIC.
// - A learned entry's flow that idles out ages the entry out.
// - On the chip, a port that the firmware shuts is shut at once. OVS lets frames
//   pass by its old flows until it has gone through all that it knows, and it
//   begins that no sooner than 5 ms after the last time: up to 5.3 ms after it
//   said that it has the new ones, and later if the machine is too busy.
//   Meanwhile the firmware could tell a neighbour, who opens a port, or open
//   another one itself, and a ring of switches was a loop. So its frames wait,
//   and so does the opening of a port, until OVS has said so and then answered
//   ten more questions, one each millisecond: the busier the machine is, the
//   longer that takes. Nothing waits after any other change.
// - The RLDP engine (loop detection: sys/rldp.h), its probes sent by
//   packet-out, so a port the firmware blocked still sends them.
#ifndef RTLSIM_FABRIC_H
#define RTLSIM_FABRIC_H

#include "fabric/compiler.h"
#include "net/openflow.h"
#include "sys/system.h"
#include "sys/rldp.h"

#include <chrono>

class fabric
{
public:
	fabric(rtl837x_system &sys, of_controller &of, const fabric_config &cfg = {});
	void update();		// recompile if anything changed, and send what waited
	void send(unsigned port, const std::vector<u8> &frame);		// one of the firmware's
	void tick() { m_rldp.trace = trace; m_rldp.tick(); }	// the RLDP engine, from the main loop
	bool trace = false;
	u64 learned = 0, aged = 0, compiles = 0;

private:
	std::vector<u32> inputs() const;

	rtl837x_system &m_sys;
	of_controller &m_of;
	fabric_config m_cfg;
	std::vector<u32> m_last;
	u64 m_version = ~0ull;
	rldp_engine m_rldp;

	// a port that the firmware shuts:
	using clock = std::chrono::steady_clock;
	u16 m_open = 0;			// the ports that the flows have as forwarding
	unsigned m_answers = 0;		// that OVS has yet to give, until the last one is shut for certain
	u32 m_question = 0;		// the last one that it was asked
	clock::time_point m_next;	// when to ask the next one
	std::vector<std::pair<unsigned, std::vector<u8>>> m_waiting;	// frames until then: the port and the frame
};

#endif
