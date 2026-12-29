// fabric.cpp - see fabric.h.
#include "fabric/fabric.h"

#include <algorithm>
#include <cstdio>
#include <cstdlib>

// The registers compile_flows() reads: ingress frame types, VLAN control,
// ingress filter, PVIDs (0x4e1c-0x4e2c), isolation (0x50c0-0x50e4), the
// per-port IGMP config (0x52a0-0x52c4, ports 0-9) that `igmp on/off` toggles,
// L2_CTRL (0x5350), whose LUT_IPMC_HASH bit turns the group entries on, and
// the reserved multicast addresses' actions with the port a trap goes to, the
// trunk groups' members, port mirroring, and the limits. Each the first of n,
// `step` apart.
static const struct { u16 reg; u8 n = 1; u16 step = 4; } s_inputs[] = {
	{0x4e10, 8}, {0x50c0, 10}, {0x52a0, 10}, {0x4f78},
	{0x5310}, {0x106c},	// MSTP_STATES, RLDP on/off
	{0x5350},		// L2_CTRL
	{0x4ecc}, {0x4ed4}, {0x4ee8}, {0x6724},	// sys/rma.h
	{0x4f38, 4},		// sys/trunk.h
	{0x6048, 2},		// sys/mirror.h
	// fabric/limits.h: a port's own, storm control's, and the chip's 64 meters
	{0x4c10}, {0x4c18, 9}, {0x4c8c}, {0x1c34, 9, 0x400}, {0x54e4, 4}, {0x54f4, 8}, {0x5cf0, 64}, {0x5df0, 64}, {0x5ef0, 2},
};

fabric::fabric(rtl837x_system &sys, of_controller &of, const fabric_config &cfg)
	: m_sys(sys), m_of(of), m_cfg(cfg), m_rldp(sys)
{
	m_rldp.out = [this](unsigned p, const std::vector<u8> &f) { m_of.packet_out(p, f); };
	m_of.packet_in = [this](unsigned port, u8 table, const u8 *f, size_t n) {
		// with loop detection on, table 0 hands up all of its frames (compiler.cpp);
		// with it off, one to an address that is trapped is a frame like others
		if (table == TABLE_CLASSIFY && n >= 14 && f[12] == 0x88 && f[13] == 0x99 && (m_sys.core().reg(0x106c) & 1)) {
			m_rldp.rx(port, f, n);
			return;
		}
		if (table != TABLE_LEARN) {
			// Table 0 hands up what the chip traps, as it came in. It tags
			// every frame it passes on, so an untagged one is a later trap
			// that popped the tag to keep the ingress format (compiler.cpp).
			bool const as_is = table == TABLE_CLASSIFY || n < 14 || f[12] != 0x81 || f[13] != 0x00;
			m_sys.nic().receive(port, f, n, as_is);
			return;
		}
		if (n < 18 || f[12] != 0x81 || f[13] != 0x00)
			return;		// table 0 tags every frame it passes on
		u16 const vid = ((f[14] << 8) | f[15]) & 0xfff;
		if (m_sys.tables().learn(f + 6, vid, port)) {
			learned++;
			if (trace)
				fprintf(stderr, "FAB: learned %02x:%02x:%02x:%02x:%02x:%02x VLAN %u on port %u\n",
					f[6], f[7], f[8], f[9], f[10], f[11], vid, port);
		}
		update();
	};
	m_of.flow_removed = [this](const flow &fl) {
		if (fl.table != TABLE_LEARN || !fl.has_src)
			return;
		// a trunk group's flow names no port: the entry's own
		int const port = fl.in_port ? int(fl.in_port) - 1 : m_sys.tables().lookup(fl.src.data(), fl.vlan_vid & 0xfff);
		if (port >= 0 && m_sys.tables().age_out(fl.src.data(), fl.vlan_vid & 0xfff, unsigned(port))) {
			aged++;
			if (trace)
				fprintf(stderr, "FAB: aged out %02x:%02x:%02x:%02x:%02x:%02x VLAN %u on port %u\n",
					fl.src[0], fl.src[1], fl.src[2], fl.src[3], fl.src[4], fl.src[5],
					fl.vlan_vid & 0xfff, port);
		}
		update();
	};
}

std::vector<u32> fabric::inputs() const
{
	std::vector<u32> v;
	for (auto &i : s_inputs)
		for (unsigned k = 0; k < i.n; k++)
			v.push_back(m_sys.core().reg(u16(i.reg + k * i.step)));
	return v;
}

void fabric::update()
{
	std::vector<u32> in = inputs();
	if (in == m_last && m_sys.tables().version == m_version)
		return;
	m_last = std::move(in);
	m_version = m_sys.tables().version;
	m_of.set_flows(compile_flows(m_sys.core(), m_sys.tables(), m_sys.board_info(), m_cfg));
	compiles++;
}


