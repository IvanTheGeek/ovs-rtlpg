// compiler.cpp - see compiler.h.
#include "fabric/compiler.h"
#include "fabric/limits.h"
#include "sys/mirror.h"
#include "sys/rma.h"
#include "sys/trunk.h"

#include <algorithm>
#include <cstdio>
#include <map>

enum : u16 {
	REG_INGRESS = 0x4e10, VLAN_CTRL = 0x4e14, VLAN_IGR_FLTR = 0x4e18, PVID_BASE = 0x4e1c,
	PORT_ISOLATION = 0x50c0, IGMP_PORT_CFG = 0x52a0, IPV4_PORT_MC_LM_ACT = 0x4f78,
	MSTP_STATES = 0x5310, RLDP_RLPP_CTRL = 0x106c, L2_CTRL = 0x5350,
};
// L2_CTRL bit 3, LUT_IPMC_HASH: how IPv4 multicast is looked up - set, by
// IP in the L3MC entries; clear, by MAC in the L2MC entries
enum : u32 { L2_CTRL_LUT_IPMC_HASH = 1u << 3 };
enum : u32 { VLAN_VALID = 1u << 25, VLAN_CVLAN_FILTER = 0x4 };
// RTL837X_IGMP_PORT_CFG: igmp on sets these trap bits per port (igmp off: flood 0x15).
enum : u32 { IGMP_TRAP = 0x2a, ETH_P_IP = 0x0800, IPPROTO_IGMP = 2 };
// RLDP probes (Realtek's RRCP EtherType) and the control register's enable bit
enum : u32 { ETH_P_RRCP = 0x8899, RLDP_EN = 0x01 };
// Metadata: bits 9:0 the ingress port's isolation mask; bit 10 set by table 0
// when the frame came in untagged (table 0 pushes a tag on every frame); bits
// 13:11 the ingress port's trunk group + 1, 0 without one; bit 14 when the chip
// keeps the frame for the CPU or drops it; bits 31:16 the OpenFlow port that
// OVS picked of a trunk group, for table 8. For a mirror port's copy, bit 37:
// one is wanted; 38: the mirror port has the frame; 39: table 0 has seen to it;
// 40 and up: which ports whose sent frames are copied have sent it.
enum : u64 { META_ISOLATION = 0x3ff, META_UNTAGGED = 0x400, META_TRUNK = 0x3800, META_PICKED = 0xffff0000 };
enum : u32 { MARK_KEPT = 14, MARK_COPY = 37, MARK_THERE = 38, MARK_SEEN = 39, MARK_SENT = 40 };
static constexpr unsigned CPU_PORT = 9;

static u16 pvid(const switch_core &core, unsigned port)
{
	u32 v = core.reg(PVID_BASE + (port >> 1) * 4);
	return (port & 1 ? v >> 12 : v) & 0xfff;
}

static bool member(u32 vlan, unsigned port) { return (vlan & VLAN_VALID) && (vlan >> port & 1); }
static bool untagged(u32 vlan, unsigned port) { return vlan >> (10 + port) & 1; }

static flow make(u8 table, u16 priority)
{
	flow f;
	f.table = table;
	f.priority = priority;
	return f;
}

// Out of the one port in `ports`, or of one of them: a trunk group's. `limited`
// has the ports with a limit on what they send out, `noted` those of which the
// mirror port has to know. OVS picks such a port also when it is the only one:
// it never picks one without a link, and what doesn't go out isn't copied.
static of_action out(u32 ports, u32 limited, u32 noted = 0)
{
	bool const lim = ports & limited, note = ports & noted;
	return ports & (ports - 1) || note ? of_action{of_action::ONE_OF, ports << 1, u8(lim || note ? TABLE_PICKED : 0)}
					   : of_action{of_action::OUTPUT, unsigned(__builtin_ctz(ports)) + 1, u8(lim ? TABLE_LIMIT_OUT : 0)};
}

std::vector<flow> compile_flows(const switch_core &core, const switch_tables &tables, const board &b, u16 links, u16 deaf,
				const fabric_config &cfg)
{
	std::vector<flow> fl;
	bool const filtering = core.reg(VLAN_CTRL) & VLAN_CVLAN_FILTER;
	std::vector<unsigned> ports;
	for (auto &p : b.ports)
		ports.push_back(p.phys);
	// MSTP_STATES, 2 bits a port: 11 forwarding; 10 learning, 01 blocking and
	// 00 disabled all forward nothing, and of these only learning learns:
	// measured on an RTL8372. The CPU port always forwards.
	auto state = [&](unsigned p) { return p == CPU_PORT ? 3 : cfg.later >> p & 1 ? 2 : core.reg(MSTP_STATES) >> (2 * p) & 3; };
	auto forwarding = [&](unsigned p) { return state(p) == 3; };
	// What a frame can go out of. Not of a port that is down at its own end alone:
	// OVS has that as up, so it would pick it of a trunk group, and have the
	// mirror port get what it doesn't send.
	u32 up = 0;
	for (unsigned p = 0; p <= CPU_PORT; p++)
		up |= u32(forwarding(p) && !(deaf >> p & 1)) << p;
	mirror const mir(core);
	u32 const noted = mir.port < 0 ? 0 : 1u << mir.port | mir.out;
	auto isolation = [&](unsigned p) -> u64 {
		u64 m = core.reg(PORT_ISOLATION + 4 * p) & 0x3ff;
		if (trunk_of(core, p) >= 0)
			m &= ~u64(trunk_ports(core, p));	// nor back out of its trunk group
		for (unsigned q : ports)
			if (!forwarding(q))
				m &= ~(1ull << q);	// nothing leaves through a port that isn't forwarding
		if (mir.out >> p & 1)
			m &= ~(1ull << p);	// OVS sends nothing back, but table 8 would have it copied
		return m;
	};
	u32 limited_out = 0;
	bool storms = false, group_storms = false;
	for (unsigned p : ports) {
		limited_out |= u32(limit_out(core, p).id != 0) << p;
		storms |= limit_storm(core, p, STORM_BROADCAST).id || limit_storm(core, p, STORM_UNICAST).id
			|| limit_storm(core, p, STORM_MULTICAST).id;
		group_storms |= limit_storm(core, p, STORM_GROUP).id != 0;
	}
	// A frame in the VLAN whose entry is `vl` goes to its members in `to`: the
	// tagged ones and the CPU first, then with the tag popped the untagged
	// ones. A trunk group is one of them, tagged as its first member is. First
	// the frame passes the storm limits in `storm`, if that isn't 0.
	auto spread = [&](flow &f, u32 vl, u64 to, u8 storm) {
		std::vector<of_action> tag, untag;
		u32 left = u32(to) & up & ((vl & VLAN_VALID) ? vl & 0x3ff : 0);
		for (unsigned p : ports) {
			if (!(left >> p & 1))
				continue;
			u32 const same = left & trunk_ports(core, p);
			(untagged(vl, p) ? untag : tag).push_back(out(same, limited_out, noted));
			left &= ~same;
		}
		if (left >> CPU_PORT & 1)
			tag.push_back({of_action::CONTROLLER});
		if (storm && !(tag.empty() && untag.empty()))
			f.actions.push_back({of_action::RESUBMIT, storm});
		f.actions.insert(f.actions.end(), tag.begin(), tag.end());
		if (!untag.empty())
			f.actions.push_back({of_action::POP_VLAN});
		f.actions.insert(f.actions.end(), untag.begin(), untag.end());
	};

	// 0: a port that is down at its own end alone takes nothing in. OVS drops its
	// frames as it is (net/openflow.h, take_link()), but for spanning tree's.
	for (unsigned p : ports)
		if (deaf >> p & 1) {
			flow drop = make(TABLE_CLASSIFY, 500);
			drop.in_port = p + 1;
			fl.push_back(drop);
		}
	// 0: a port that isn't forwarding takes in only BPDUs, which reach the CPU
	// (silicon: "BPDUs reach the CPU even on a blocked port"; LACP doesn't,
	// unless it is trapped, below), and IGMP, further below. While it is
	// learning, every frame goes on for its source to be learned, as one does
	// that the chip keeps, below.
	for (unsigned p : ports) {
		if (forwarding(p))
			continue;
		std::vector<of_action> learn;
		if (state(p) == 2)
			learn = {{of_action::MARK, MARK_KEPT}, {of_action::RESUBMIT, TABLE_CLASSIFY}};
		flow drop = make(TABLE_CLASSIFY, 250);
		drop.in_port = p + 1;
		drop.meta_mask = learn.empty() ? 0 : 1ull << MARK_KEPT;
		drop.actions = learn;
		fl.push_back(drop);
		flow bpdu = make(TABLE_CLASSIFY, 260);
		bpdu.in_port = p + 1;
		bpdu.has_dst = true;
		bpdu.dst = {0x01, 0x80, 0xc2, 0x00, 0x00, 0x00};
		bpdu.meta_mask = 1ull << MARK_KEPT;	// one that is trapped has been there
		bpdu.actions.push_back({of_action::CONTROLLER});
		bpdu.actions.insert(bpdu.actions.end(), learn.begin(), learn.end());
		fl.push_back(bpdu);
	}
	// 0: the reserved multicast addresses that the firmware has the chip trap
	// or drop (sys/rma.h), from any port and before anything else. Then the
	// frame goes the way of any other, for the chip to learn its source where it
	// learns that of others, and ends in table 2.
	for (auto &r : RESERVED_MACS) {
		rma const act = rma_action(core, r);
		if (act == rma::FORWARD)
			continue;
		flow f = make(TABLE_CLASSIFY, 270);
		f.has_dst = true;
		f.dst = {0x01, 0x80, 0xc2, 0x00, 0x00, r.last};
		f.meta_mask = 1ull << MARK_KEPT;
		if (act == rma::TRAP)
			f.actions.push_back({of_action::CONTROLLER});
		f.actions.push_back({of_action::MARK, MARK_KEPT});
		f.actions.push_back({of_action::RESUBMIT, TABLE_CLASSIFY});
		fl.push_back(f);
	}
	// 0: with loop detection on, every RLDP probe goes to the chip's RLDP
	// engine (fabric.cpp), from any port, a blocked one too: the engine keeps
	// probing through a port the firmware blocked.
	if (core.reg(RLDP_RLPP_CTRL) & RLDP_EN) {
		flow r = make(TABLE_CLASSIFY, 400);
		r.eth_type = ETH_P_RRCP;
		r.actions.push_back({of_action::CONTROLLER});
		fl.push_back(r);
	}

	// 0: what comes in where the mirror port may get something of it. All else
	// here and in the other tables is done for the frame first, and then table 9
	// looks whether the mirror port gets a copy. It looks like what was kept last:
	// the frame as it came in, or as table 8 has it go out.
	for (unsigned p : ports) {
		bool const in = mir.in >> p & 1;
		if (!mir.from(core, p) || !(in || mir.out & ~(1u << p)))
			continue;
		flow f = make(TABLE_CLASSIFY, 300);
		f.in_port = p + 1;
		f.meta_mask = 1ull << MARK_SEEN;
		f.actions.push_back({of_action::MARK, MARK_SEEN});
		if (in) {
			f.actions.push_back({of_action::MARK, MARK_COPY});
			f.actions.push_back({of_action::KEEP_TAG});
		}
		f.actions.push_back({of_action::RESUBMIT, TABLE_CLASSIFY});
		f.actions.push_back({of_action::RESUBMIT, TABLE_MIRROR});
		fl.push_back(f);
	}

	// IGMP snooping is on (`igmp on`) if any port carries the trap bits. Scan all
	// ports, not just this board's, since the firmware programs its own MIN..MAX
	// range and IGMP_TRAP_CFG is not cleared on `igmp off`. (A flood/off port
	// reads 0x15, an unprogrammed one 0, neither of which match.)
	bool igmp_on = false;
	for (unsigned p = 0; p <= CPU_PORT; p++)
		if ((core.reg(IGMP_PORT_CFG + 4 * p) & IGMP_TRAP) == IGMP_TRAP) {
			igmp_on = true;
			break;
		}

	// 0: classify. What a port takes in goes on; if it isn't forwarding, that is
	// IGMP alone, while it is trapped (table 2). An RTL8372's CPU got all 48
	// reports each from a port that was disabled, blocking and learning.
	// (RTLPlayground's firmware drops them while its spanning tree is on.)
	auto take = [&](unsigned p, flow f) {
		fl.push_back(f);
		if (forwarding(p) || !igmp_on)
			return;
		f.priority = 250 + f.priority / 100;
		f.eth_type = ETH_P_IP;
		f.ip_proto = IPPROTO_IGMP;
		if (state(p) != 2)
			f.goto_table = TABLE_L2;	// nobody is learned
		fl.push_back(f);
	};
	for (unsigned p : ports) {
		unsigned const mode = (core.reg(REG_INGRESS) >> (2 * p)) & 3;
		bool const filter = filtering && (core.reg(VLAN_IGR_FLTR) >> p & 1);
		u16 const pv = pvid(core, p);
		u64 const trunk = u64(trunk_of(core, p) + 1) << 11;
		u64 const meta = isolation(p) | trunk, meta_mask = META_ISOLATION | (trunk ? META_TRUNK : 0);
		std::vector<of_action> limit;
		if (limit_in(core, p).id)
			limit.push_back({of_action::RESUBMIT, TABLE_LIMIT_IN});
		if (mode != 1 && (!filter || member(tables.vlan(pv), p))) {
			for (int tagged = 0; tagged < 2; tagged++) {	// untagged, priority-tagged
				flow f = make(TABLE_CLASSIFY, 200);
				f.in_port = p + 1;
				f.vlan_vid = tagged ? flow::VID_PRESENT : 0;
				f.actions = limit;
				if (!tagged)
					f.actions.push_back({of_action::PUSH_VLAN, 0x8100});
				f.actions.push_back({of_action::SET_VID, pv});
				f.write_meta = meta | (tagged ? 0 : META_UNTAGGED);
				f.write_meta_mask = meta_mask | META_UNTAGGED;
				f.goto_table = TABLE_LEARN;
				take(p, f);
			}
		}
		if (mode == 2)
			continue;
		if (mode == 1) {	// a tag with VLAN number 0 has a priority only: the frame counts as untagged
			flow f = make(TABLE_CLASSIFY, 252);	// before take()'s for IGMP
			f.in_port = p + 1;
			f.vlan_vid = flow::VID_PRESENT;
			fl.push_back(f);
		}
		if (!filter) {
			flow f = make(TABLE_CLASSIFY, 100);
			f.in_port = p + 1;
			f.vlan_vid = flow::VID_PRESENT;
			f.vlan_mask = flow::VID_PRESENT;
			f.actions = limit;
			f.write_meta = meta;
			f.write_meta_mask = meta_mask;
			f.goto_table = TABLE_LEARN;
			take(p, f);
			continue;
		}
		for (unsigned v = 1; v < 4095; v++) {
			if (!member(tables.vlan(v), p))
				continue;
			flow f = make(TABLE_CLASSIFY, 100);
			f.in_port = p + 1;
			f.vlan_vid = flow::VID_PRESENT | v;
			f.actions = limit;
			f.write_meta = meta;
			f.write_meta_mask = meta_mask;
			f.goto_table = TABLE_LEARN;
			take(p, f);
		}
	}

	// 1: learn, 2: L2
	for (auto &e : tables.l2()) {
		if (!e.present || switch_tables::aged_out(e))
			continue;
		u8 mac[6];
		u16 vid;
		switch_tables::key(e, mac, &vid);
		if (mac[0] & 1 || switch_tables::is_l3mc(e))
			continue;	// multicast entries (L3MC): IGMP forwarding is phase 4
		unsigned const q = switch_tables::port(e);
		flow l = make(TABLE_LEARN, 100);
		l.vlan_vid = flow::VID_PRESENT | vid;
		l.has_src = true;
		std::copy(mac, mac + 6, l.src.begin());
		bool const cut_off = !(links >> q & 1) && links & trunk_ports(core, q) && !switch_tables::is_static(e);
		if (q != CPU_PORT && trunk_of(core, q) >= 0 && !cut_off) {
			// known on each port of its trunk group. (The chip's entry goes
			// to the port of the last frame. This one does so while each is
			// told of, and when its own has lost its link.)
			l.meta = u64(trunk_of(core, q) + 1) << 11;
			l.meta_mask = META_TRUNK;
		} else if (q != CPU_PORT)
			l.in_port = q + 1;	// the CPU's own: from no front port
		if (!switch_tables::is_static(e) && !(cfg.cabled >> q & 1)) {
			l.idle_timeout = cfg.ageing_s;
			l.send_removed = true;
			if (e.watch)		// it has moved: sys/tables.h, learn()
				l.actions.push_back({of_action::CONTROLLER});
		}
		l.goto_table = TABLE_L2;
		fl.push_back(l);

		flow d = make(TABLE_L2, 100);
		d.vlan_vid = flow::VID_PRESENT | vid;
		d.has_dst = true;
		std::copy(mac, mac + 6, d.dst.begin());
		flow drop = d;
		drop.priority = 90;	// isolated from the ingress port
		fl.push_back(drop);
		u32 const to = trunk_ports(core, q) & up;	// its port, or those of its trunk group
		d.meta = d.meta_mask = to ? to & -to : 1u << q;
		if (q == CPU_PORT)
			d.actions.push_back({of_action::CONTROLLER});
		else if (to) {
			if (untagged(tables.vlan(vid), q))
				d.actions.push_back({of_action::POP_VLAN});
			d.actions.push_back(out(to, limited_out, noted));
		}
		fl.push_back(d);
	}
	flow learn = make(TABLE_LEARN, 0);
	learn.actions.push_back({of_action::CONTROLLER});
	learn.goto_table = TABLE_L2;
	fl.push_back(learn);
	flow miss = make(TABLE_L2, 0);
	miss.goto_table = TABLE_FLOOD;
	fl.push_back(miss);
	flow kept = make(TABLE_L2, 200);	// no further with what the chip keeps
	kept.meta = kept.meta_mask = 1ull << MARK_KEPT;
	fl.push_back(kept);

	// IGMP snoop: with `igmp on` the chip traps IGMP to the CPU, which forwards
	// it (RTLPlayground #904). Trap IGMP (IP proto 2) to the controller above
	// the unicast entries, so a multicast IGMP frame reaches the firmware with
	// its ingress port (the CPU tag cpu_nic::receive() adds) instead of being
	// flooded. On silicon a trapped frame keeps its ingress tagging: one that
	// came in untagged reaches the CPU with no 802.1Q tag (switch-bench: the
	// pre-#904 handler, which takes only untagged frames, learns from an
	// untagged report and not from a VID 1 or VID 0 tagged one), unlike every
	// other frame to the CPU. So pop the tag table 0 pushed; fabric.cpp hands
	// an untagged frame to the NIC as it is.
	if (igmp_on) {
		flow t = make(TABLE_L2, 150);
		t.eth_type = ETH_P_IP;
		t.ip_proto = IPPROTO_IGMP;
		t.actions.push_back({of_action::CONTROLLER});
		fl.push_back(t);
		t.priority = 151;
		t.meta = t.meta_mask = META_UNTAGGED;
		t.vlan_vid = t.vlan_mask = flow::VID_PRESENT;	// pop_vlan needs it in the match
		t.actions.insert(t.actions.begin(), {of_action::POP_VLAN});
		fl.push_back(t);
	}

	// 3: flood, once per VLAN and isolation mask that some port has
	std::vector<u64> masks;
	for (unsigned p : ports)
		if (std::find(masks.begin(), masks.end(), isolation(p)) == masks.end())
			masks.push_back(isolation(p));
	for (unsigned v = 1; v < 4095; v++) {
		u32 const vl = tables.vlan(v);
		if (!(vl & VLAN_VALID))
			continue;
		for (u64 m : masks) {
			flow f = make(TABLE_FLOOD, 100);
			f.vlan_vid = flow::VID_PRESENT | v;
			f.meta = m;
			f.meta_mask = 0x3ff;
			spread(f, vl, m, storms ? TABLE_STORM : 0);
			if (!f.actions.empty())
				fl.push_back(f);
		}
	}

	// 2: IP multicast to a group with an L2MC entry - (group MAC, VID) and a
	// member mask (RTLPlayground's non-IPMC_USES_L3MC path, entry_to_l2mc;
	// LUT_IPMC_HASH clear) - goes to the entry's members in that VLAN only, tagged and
	// untagged as table 3 does, within the isolation mask; an empty set drops.
	// Only 01:00:5e (IPv4 multicast): the static entries RTLPlayground installs
	// for 01:80:c2:00:00:00, for a chip that forwards it, are not modelled yet.
	bool const ip_lookup = core.reg(L2_CTRL) & L2_CTRL_LUT_IPMC_HASH;
	for (auto &e : tables.l2()) {
		if (ip_lookup || !e.present || switch_tables::is_l3mc(e))
			continue;
		u8 mac[6];
		u16 vid;
		switch_tables::key(e, mac, &vid);
		if (mac[0] != 0x01 || mac[1] != 0x00 || mac[2] != 0x5e)
			continue;
		u32 const vl = tables.vlan(vid);
		if (!(vl & VLAN_VALID))
			continue;
		unsigned const mm = switch_tables::l3mc_mask(e);	// same mask layout
		for (u64 m : masks) {
			flow f = make(TABLE_L2, 120);
			f.vlan_vid = flow::VID_PRESENT | vid;
			f.meta = m;
			f.meta_mask = 0x3ff;
			f.has_dst = true;
			std::copy(mac, mac + 6, f.dst.begin());
			spread(f, vl, m & mm, group_storms ? TABLE_STORM_GROUP : 0);
			fl.push_back(f);
		}
	}

	// 2: IP multicast to a snooped group - an L3MC entry (IPMC_USES_L3MC) - goes
	// only to the entry's member ports, never flooded. The entry has no VLAN, so
	// per VLAN the members that are also VLAN members get it, tagged and
	// untagged as table 3 does, within the isolation mask; an empty set drops.
	// Below the IGMP trap (150), so IGMP itself still goes to the CPU.
	// Forwarding is (*,G)-only: the chip keys the lookup on (SIP=0, DIP), so a
	// source-specific entry (SIP!=0) sits in the table but never forwards -
	// measured on switch-bench: with both a (*,G) and an (S,G) entry for a
	// group, a stream matching the (S,G) source still goes to the (*,G)
	// members. The firmware only ever programs SIP=0, so this matches it.
	// Only while LUT_IPMC_HASH is set (IP lookup): clear, an L3MC entry isn't
	// looked at and the group goes as unknown multicast - measured on the 8x,
	// 2026-12-02: #904's igmp_filter() clears the bit until a querier is seen,
	// and a joined group then reaches every port; pre-#904 firmware set it at
	// igmp on, and the group reached its member alone.
	for (auto &e : tables.l2()) {
		if (!ip_lookup || !e.present || !switch_tables::is_l3mc(e))
			continue;
		u8 dip[4], sip[4];
		switch_tables::l3mc_dip(e, dip);
		switch_tables::l3mc_sip(e, sip);
		u32 const d = (u32(dip[0]) << 24) | (u32(dip[1]) << 16) | (u32(dip[2]) << 8) | dip[3];
		if (sip[0] || sip[1] || sip[2] || sip[3])
			continue;		// (S,G): in the table but never forwards on this chip
		unsigned const mm = switch_tables::l3mc_mask(e);
		for (unsigned v = 1; v < 4095; v++) {
			u32 const vl = tables.vlan(v);
			if (!(vl & VLAN_VALID))
				continue;
			for (u64 m : masks) {
				flow f = make(TABLE_L2, 120);
				f.vlan_vid = flow::VID_PRESENT | v;
				f.meta = m;
				f.meta_mask = 0x3ff;
				f.eth_type = ETH_P_IP;
				f.has_ipv4_dst = true;
				f.ipv4_dst = d;
				spread(f, vl, m & mm, group_storms ? TABLE_STORM_GROUP : 0);
				fl.push_back(f);	// no actions: a known group with no member here drops
			}
		}
	}

	// 2: IPv4 multicast no L3MC entry matched (the lookup missed), per ingress
	// port by RTL837X_IPV4_PORT_MC_LM_ACT, 2 bits a port: 00 flood (table 3;
	// IPV4_UNKN_MC_FLD_PMSK, the firmware's default all ports, isn't
	// modelled), 01 drop, 10 trap, 11 to the router ports (not modelled:
	// flooded). `igmp on` sets drop. Silicon still floods 224.0.0.0/24
	// (switch-bench: 224.0.0.251 reaches every port while 239.x drops).
	u32 const lm = core.reg(IPV4_PORT_MC_LM_ACT);
	bool miss_any = false;
	for (unsigned p : ports) {
		unsigned const act = lm >> (2 * p) & 3;
		if (act != 1 && act != 2)
			continue;
		flow f = make(TABLE_L2, 110);
		f.in_port = p + 1;
		f.eth_type = ETH_P_IP;
		f.has_ipv4_dst = true;
		f.ipv4_dst = 0xe0000000;
		f.ipv4_dst_mask = 0xf0000000;
		if (act == 2)
			f.actions.push_back({of_action::CONTROLLER});
		fl.push_back(f);
		miss_any = true;
	}
	if (miss_any) {
		flow f = make(TABLE_L2, 115);
		f.eth_type = ETH_P_IP;
		f.has_ipv4_dst = true;
		f.ipv4_dst = 0xe0000000;
		f.ipv4_dst_mask = 0xffffff00;
		f.goto_table = TABLE_FLOOD;
		fl.push_back(f);
	}

	// 4 to 7: the limits, 8: the port that was picked, and 9: the mirror port's copy.
	// That looks as the lowest of the copied ports sends it, but the first ones to
	// send are those with a tag. So each notes that it did, and looks for a lower one.
	compile_limits(core, ports, fl);
	for (unsigned p : ports) {
		u32 const group = trunk_ports(core, p);
		if (!(group & noted || (trunk_of(core, p) >= 0 && group & limited_out)))
			continue;
		flow f = make(TABLE_PICKED, 1);
		f.meta = u64(p + 1) << 16;
		f.meta_mask = META_PICKED;
		of_action const send = out(1u << p, limited_out);
		if (int(p) == mir.port)
			f.actions.push_back({of_action::MARK, MARK_THERE});
		if (mir.out >> p & 1) {
			if (u64 const lower = mir.out & ((1u << p) - 1)) {
				flow sent = f;
				sent.actions.push_back(send);
				fl.push_back(sent);
				f.priority = 2;
				f.meta_mask |= lower << MARK_SENT;
			}
			f.actions.push_back({of_action::MARK, MARK_COPY});
			f.actions.push_back({of_action::MARK, MARK_SENT + p});
			f.actions.push_back({of_action::KEEP_TAG});
		}
		f.actions.push_back(send);
		fl.push_back(f);
	}
	if (mir.port >= 0) {
		flow f = make(TABLE_MIRROR, 1);
		f.meta = 1ull << MARK_COPY;
		f.meta_mask = 1ull << MARK_COPY | 1ull << MARK_THERE;
		f.meter = limit_copies(core, unsigned(mir.port));
		f.actions.push_back({of_action::KEPT_TAG});
		f.actions.push_back(out(1u << mir.port, limited_out));
		fl.push_back(f);
	}
	return fl;
}

std::string flows_text(const std::vector<flow> &flows)
{
	std::vector<std::pair<std::string, std::string>> rows;
	for (auto &f : flows) {
		char k[16];
		snprintf(k, sizeof k, "%u %05u ", f.table, 65535 - f.priority);
		rows.emplace_back(k + f.match_text(), f.text());
	}
	std::sort(rows.begin(), rows.end());
	std::map<u32, std::string> meters;
	for (auto &f : flows)
		if (f.meter.id)
			meters[f.meter.id] = f.meter.text();
	std::string s;
	for (auto &m : meters)
		s += m.second + "\n";
	for (auto &r : rows)
		s += r.second + "\n";
	return s;
}
