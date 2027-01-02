// cable.h - what the two ends of a cable say to each other, when a port's other
// end is another rtlsim's port.
//
// Open vSwitch carries their frames and tells each whether the cable is in
// (net/openflow.h), but not what the other end offers to link at: it has no
// place for that. So each end has a UNIX datagram socket of its own and sends to
// the other's, two bytes each time: one of these, and what it offers
// (sys/system.h, offers()), a bit for each way to link.
//   BEGINS  it begins to negotiate, offering this, or nothing any more. The link
//           goes, and is back if the other end offers some of that
//   ANSWER  to BEGINS: what this end offers, which hasn't begun anew
// An end begins when rtlsim starts, and then each time that the firmware has it
// do so. One that isn't there yet misses that, and hears it when it begins
// itself. What an end said last holds until it says something else, also when
// its rtlsim has ended.
#ifndef RTLSIM_CABLE_H
#define RTLSIM_CABLE_H

#include "emu.h"

#include <functional>
#include <string>

class cable_end
{
public:
	// The paths of this end's socket, which is made, and of the other's. Throws on failure.
	cable_end(const std::string &here, const std::string &there);
	~cable_end();

	void begin() { m_begins = true; }
	// Take what the other end said, and say what there is to say: that this one
	// began, or an answer. offers: what it offers now.
	void poll(const std::function<u8()> &offers, const std::function<void(u8 offers, bool begins)> &heard);

private:
	std::string m_here, m_there;
	int m_socket = -1;
	bool m_begins = true, m_answer = false;		// not said yet
};

#endif
