// flow.h - an OpenFlow 1.3 flow as the compiler makes them: the few match
// fields, instructions and actions the switch's pipeline needs, and its text
// (close to ovs-ofctl's) for golden tests.
#ifndef RTLSIM_FLOW_H
#define RTLSIM_FLOW_H

#include "emu.h"

#include <array>
#include <string>
#include <vector>

struct of_action {
	enum type_t { OUTPUT, CONTROLLER, PUSH_VLAN, POP_VLAN, SET_VID, ONE_OF, RESUBMIT, MARK, KEEP_TAG, KEPT_TAG } type;
	u32 arg = 0;		// OUTPUT: OpenFlow port; SET_VID: the VID; ONE_OF: bit n OpenFlow
				// port n, of which OVS picks one that has a link (sys/trunk.h);
				// RESUBMIT: the table to do what it has for the frame, and come back;
				// MARK: the bit of metadata to set. KEEP_TAG keeps the VLAN tag that
				// the frame has, or that it has none, and KEPT_TAG gives it that again
	// OUTPUT: a table to look the port up in as if the frame came from there. A
	// meter in it that drops the frame drops this output alone.
	// ONE_OF: the table that has the output for the port that was picked, which
	// it finds in metadata bits 31:16.
	u8 table = 0;
};

// A limit on the frames of a flow. Open vSwitch drops those that are over it.
struct of_meter {
	u32 id = 0;		// 0: none
	bool frames = false;	// the rate in frames a second and the burst in frames, or in kbit/s and kbit
	u32 rate = 0, burst = 0;

	std::string text() const;
};

struct flow {
	static constexpr u32 PORT_CONTROLLER = 0xfffffffd;
	static constexpr u16 VID_PRESENT = 0x1000;
	static constexpr std::array<u8, 6> EXACT = {0xff, 0xff, 0xff, 0xff, 0xff, 0xff};

	u8 table = 0;
	u16 priority = 0;
	// match; absent unless set
	u32 in_port = 0;			// 0: any
	int vlan_vid = -1;			// OXM vlan_vid: 0 no tag, VID_PRESENT | vid
	u16 vlan_mask = 0x1fff;
	bool has_src = false, has_dst = false;
	std::array<u8, 6> src{}, dst{}, dst_mask = EXACT;
	u64 meta = 0, meta_mask = 0;
	int eth_type = -1;			// OXM eth_type; -1 absent (needed to match the L3 fields)
	int ip_proto = -1;			// OXM ip_proto; -1 absent
	int arp_op = -1, udp_dst = -1;		// -1 absent
	bool has_ipv4_src = false, has_ipv4_dst = false;
	u32 ipv4_src = 0, ipv4_dst = 0;
	u32 ipv4_dst_mask = 0xffffffff;		// a prefix, e.g. 0xf0000000 for 224.0.0.0/4
	// instructions
	of_meter meter;				// before all else
	std::vector<of_action> actions;		// apply-actions
	u64 write_meta = 0, write_meta_mask = 0;
	int goto_table = -1;
	u16 idle_timeout = 0;
	bool send_removed = false;
	u64 cookie = 0;				// of_controller's: one for each time it is installed

	// the table, priority and match: what tells two flows apart
	std::string match_text() const;
	std::string text() const;
};

#endif
