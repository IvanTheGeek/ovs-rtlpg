// openflow.h - rtlsim as the OpenFlow 1.3 controller of an OVS bridge whose
// ports are the switch's front ports.
//
// rtlsim listens on a UNIX socket; the bridge connects to it
// (ovs-vsctl set-controller BR unix:PATH, fail_mode=secure). On connect it
// replaces the flow table, asks for the port list and follows port status.
// OpenFlow port N is physical port N - 1 (OpenFlow has no port 0).
//
// The flows are what set_flows() was last given (fabric/compiler.h); until
// then one table-miss flow to the controller, so every frame on a front port
// is a packet-in for the CPU port. set_flows() sends only the difference to
// what is installed (adds, and strict deletes), and a reconnect installs the
// whole set again. Either is one bundle, so the switch goes from the old flows
// to the new ones in one step, and no frame meets a part of them. The meters that
// the flows name are kept up with them, outside of it. The CPU's frames are
// packet-outs.
//
// Messages: HELLO, ECHO, FEATURES, SET_CONFIG, FLOW_MOD, METER_MOD, PORT_DESC,
// PORT_STATS, PORT_MOD, PORT_STATUS, PACKET_IN, PACKET_OUT, FLOW_REMOVED,
// BARRIER, bundles (an extension of 1.3), ERROR (logged; one about a bundle has
// all flows sent anew).
#ifndef RTLSIM_OPENFLOW_H
#define RTLSIM_OPENFLOW_H

#include "emu.h"
#include "fabric/flow.h"

#include <chrono>
#include <ctime>
#include <functional>
#include <map>
#include <string>
#include <vector>

class of_controller
{
public:
	explicit of_controller(const std::string &path);	// throws on failure
	~of_controller();

	int fd() const { return m_conn >= 0 ? m_conn : m_listen; }
	bool connected() const { return m_conn >= 0; }
	void poll();
	void packet_out(unsigned phys_port, const std::vector<u8> &frame);
	// Takes the link from both ends of a port's cable (2): the port goes down,
	// so that what is on it loses the link too. Or from this end alone (1): what
	// is on it keeps its link, and nothing goes in or out. 0 gives it back. A
	// port that was so already is left alone, both ways: one that is down has
	// its cable pulled at this end.
	void take_link(unsigned phys_port, int ends);
	void set_flows(const std::vector<flow> &flows);
	// Ask the switch to say when it has done all that it was sent so far. Returns
	// the question's number. With no switch there, each counts as answered.
	u32 ask();
	bool answered(u32 question) const { return m_conn < 0 || int32_t(m_answered - question) >= 0; }
	size_t flows_installed() const { return m_installed.size(); }

	// A frame a flow in `table` sent to the controller.
	std::function<void(unsigned phys_port, u8 table, const u8 *frame, size_t len)> packet_in;
	// A flow with send_flow_rem went (idle timeout): its table and match.
	std::function<void(const flow &f)> flow_removed;
	// A port appeared, changed or went away: up = link up and not disabled.
	std::function<void(unsigned phys_port, bool exists, bool up)> port_status;
	// What the switch has counted on a port, in and out: when it connects, and
	// then four times a second, and when a port stops or starts to let frames in
	// (take_link()). shut: it has let nothing in since the last time.
	struct port_count {
		u64 frames[2] = {}, bytes[2] = {};
	};
	std::function<void(unsigned phys_port, const port_count &c, bool shut)> port_counts;
	bool trace = false;

private:
	void send(u8 type, const std::vector<u8> &body, u32 xid = 0);
	bool receive();
	void handle(u8 type, u32 xid, const u8 *body, size_t len);
	void port(const u8 *p, bool deleted);
	void port_mod(unsigned phys_port);
	void start();
	void replace();
	void sync();
	void ask_counts();
	void bundle(u16 type);
	void flow_mod(u8 command, const flow &f);
	void meter_mod(u16 command, const of_meter &m);
	void drop();

	std::string m_path;
	int m_listen = -1, m_conn = -1;
	std::vector<u8> m_in;
	u32 m_xid = 1;
	u32 m_answered = 0;			// the last BARRIER_REQUEST that was
	struct port_info {
		bool there = false;
		u32 config = 0;			// OFPPC_ bits, as the switch has them
		u32 want = 0, ours = 0;		// take_link()'s wish; those that are set by it
		u8 mac[6] = {};
	} m_ports[10];
	bool m_counts_asked = false;
	std::chrono::steady_clock::time_point m_counts_next;
	bool m_bundles = true, m_open = false;			// flow_mod() goes into one; there is one
	std::vector<flow> m_flows;				// what should be installed
	std::map<std::string, flow> m_installed;		// by match text
	std::map<u32, of_meter> m_meters;			// installed, by ID
	u64 m_cookie = u64(time(nullptr)) << 32;		// the last flow's; another run has others
};

#endif
