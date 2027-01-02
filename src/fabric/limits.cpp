// limits.cpp - see limits.h.
#include "fabric/limits.h"
#include "fabric/compiler.h"

#include <algorithm>

enum : u16 {
	IGBW_CTRL = 0x4c10, IGBW_PORT_CTRL = 0x4c18, IGBW_PORT_FC_CTRL = 0x4c8c, EGBW_PORT_CTRL = 0x1c34,
	STORM_CTRL = 0x54e4, STORM_MIDX = 0x54f4, METER_RATE = 0x5cf0, METER_BURST = 0x5df0, METER_MODE = 0x5ef0,
};
// IGBW_CTRL: what comes in without being limited
enum : u32 { ADM_IGMP = 0x01, ADM_RTKPKT = 0x02, ADM_BPDU = 0x04, ADM_RMA = 0x08, ADM_ARPREQ = 0x10, ADM_DHCP = 0x20 };
// OpenFlow's numbers for the meters: the chip's own + 1, and those of the ports'
// limits, which have none there, by the OpenFlow port
enum : u32 { METER_CHIP = 1, METER_IN = 100, METER_OUT = 200, METER_COPIES = 300 };

// A port's own limit. In kbit/s, and the bucket in kbit: 64 KB as on the chip, or
// a quarter of a second's worth where that has the other end or the frames wait
static of_meter port_limit(u32 id, u32 reg, bool waits)
{
	u32 const rate = (reg & 0xfffff) * 16;
	return reg >> 20 & 1 ? of_meter{id, false, std::max(rate, 1u), std::max(rate / (waits ? 4 : 200), 525u)} : of_meter{};
}

of_meter limit_in(const switch_core &core, unsigned port)
{
	return port_limit(METER_IN + port + 1, core.reg(u16(IGBW_PORT_CTRL + 4 * port)), core.reg(IGBW_PORT_FC_CTRL) >> port & 1);
}

of_meter limit_out(const switch_core &core, unsigned port)
{
	return port_limit(METER_OUT + port + 1, core.reg(u16(EGBW_PORT_CTRL + 0x400 * port)), true);
}

of_meter limit_copies(const switch_core &core, unsigned port)
{
	return port_limit(METER_COPIES + port + 1, core.reg(u16(EGBW_PORT_CTRL + 0x400 * port)), false);
}

of_meter limit_storm(const switch_core &core, unsigned port, storm kind)
{
	if (!(core.reg(u16(STORM_CTRL + 4 * kind)) >> port & 1))
		return {};
	// STORM_MIDX: 6 bits a port, five ports a register, two registers a kind
	unsigned const m = core.reg(u16(STORM_MIDX + 8 * kind + 4 * (port / 5))) >> 6 * (port % 5) & 0x3f;
	bool const frames = core.reg(u16(METER_MODE + 4 * (m / 32))) >> m % 32 & 1;
	u32 const rate = core.reg(u16(METER_RATE + 4 * m)) & 0xffffff, burst = core.reg(u16(METER_BURST + 4 * m)) & 0xfffffff;
	// Open vSwitch can't take a rate of 0, and takes a burst of 0 for a second's worth. It fills
	// a meter up by whole milliseconds, and one that holds less than one at its rate never
	return {METER_CHIP + m, frames, std::max(rate, 1u), std::max({frames ? burst : (burst * 8 + 999) / 1000, rate / 100, 1u})};
}

void compile_limits(const switch_core &core, const std::vector<unsigned> &ports, std::vector<flow> &fl)
{
	auto add = [&](u8 table, u16 priority, unsigned in_port, const of_meter &m) -> flow & {
		flow f;
		f.table = table;
		f.priority = priority;
		f.in_port = in_port;
		f.meter = m;
		fl.push_back(f);
		return fl.back();
	};
	auto to = [](flow &f, std::array<u8, 6> dst, std::array<u8, 6> mask) {
		f.has_dst = true;
		f.dst = dst;
		f.dst_mask = mask;
	};
	static constexpr std::array<u8, 6> BROADCAST = flow::EXACT, GROUP_BIT = {1};

	bool in = false;
	for (unsigned p : ports) {
		if (of_meter const m = limit_in(core, p); m.id) {
			add(TABLE_LIMIT_IN, 1, p + 1, m);
			in = true;
		}
		if (of_meter const m = limit_out(core, p); m.id)
			add(TABLE_LIMIT_OUT, 1, p + 1, m);

		of_meter const broadcast = limit_storm(core, p, STORM_BROADCAST), multicast = limit_storm(core, p, STORM_MULTICAST);
		if (broadcast.id || multicast.id)	// without a limit, too: it isn't the other's
			to(add(TABLE_STORM, 2, p + 1, broadcast), BROADCAST, flow::EXACT);
		if (multicast.id)
			to(add(TABLE_STORM, 1, p + 1, multicast), GROUP_BIT, GROUP_BIT);
		if (of_meter const m = limit_storm(core, p, STORM_UNICAST); m.id)
			to(add(TABLE_STORM, 1, p + 1, m), {}, GROUP_BIT);
		if (of_meter const m = limit_storm(core, p, STORM_GROUP); m.id)
			add(TABLE_STORM_GROUP, 1, p + 1, m);
	}
	if (!in)
		return;
	u32 const ctrl = core.reg(IGBW_CTRL);
	auto pass = [&](u32 bit, auto match) {
		if (ctrl & bit)
			match(add(TABLE_LIMIT_IN, 2, 0, {}));
	};
	auto udp_to = [](u16 port) {
		return [port](flow &f) { f.eth_type = 0x0800; f.ip_proto = 17; f.udp_dst = port; };
	};
	pass(ADM_IGMP, [](flow &f) { f.eth_type = 0x0800; f.ip_proto = 2; });
	pass(ADM_RTKPKT, [](flow &f) { f.eth_type = 0x8899; });
	pass(ADM_BPDU, [&](flow &f) { to(f, {0x01, 0x80, 0xc2}, flow::EXACT); });
	pass(ADM_RMA, [&](flow &f) { to(f, {0x01, 0x80, 0xc2}, {0xff, 0xff, 0xff, 0xff, 0xff, 0xf0}); });
	pass(ADM_ARPREQ, [](flow &f) { f.eth_type = 0x0806; f.arp_op = 1; });
	pass(ADM_DHCP, udp_to(67));
	pass(ADM_DHCP, udp_to(68));
}
