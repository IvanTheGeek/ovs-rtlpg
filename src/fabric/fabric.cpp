// fabric.cpp - see fabric.h.
#include "fabric/fabric.h"

#include <algorithm>
#include <cstdio>
#include <cstdlib>

// The registers compile_flows() reads: ingress frame types, VLAN control,
// ingress filter, PVIDs (0x4e1c-0x4e2c), isolation (0x50c0-0x50e4), the
// per-port IGMP config (0x52a0-0x52c4, ports 0-9) that `igmp on/off` toggles,
// L2_CTRL (0x5350), whose LUT_IPMC_HASH bit turns the group entries on, and
// the reserved multicast addresses' actions with the port a trap goes to, and
// the trunk groups' members.
static const u16 s_inputs[] = {
	0x4e10, 0x4e14, 0x4e18, 0x4e1c, 0x4e20, 0x4e24, 0x4e28, 0x4e2c,
	0x50c0, 0x50c4, 0x50c8, 0x50cc, 0x50d0, 0x50d4, 0x50d8, 0x50dc, 0x50e0, 0x50e4,
	0x52a0, 0x52a4, 0x52a8, 0x52ac, 0x52b0, 0x52b4, 0x52b8, 0x52bc, 0x52c0, 0x52c4,
	0x4f78,
	0x5310, 0x106c,		// MSTP_STATES, RLDP on/off
	0x5350,			// L2_CTRL
	0x4ecc, 0x4ed4, 0x4ee8, 0x6724,	// sys/rma.h
	0x4f38, 0x4f3c, 0x4f40, 0x4f44,	// sys/trunk.h
};

fabric::fabric(rtl837x_system &sys, of_controller &of, const fabric_config &cfg)
	: m_sys(sys), m_of(of), m_cfg(cfg), m_rldp(sys)
{
	m_rldp.out = [this](unsigned p, const std::vector<u8> &f) { m_of.packet_out(p, f); };
	m_of.packet_in = [this](unsigned port, u8 table, const u8 *f, size_t n) {
		if (table == TABLE_CLASSIFY && n >= 14 && f[12] == 0x88 && f[13] == 0x99) {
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
		early e{std::chrono::steady_clock::now(), port, u16(((f[14] << 8) | f[15]) & 0xfff), {}};
		std::copy(f + 6, f + 12, e.mac);
		if (m_sys.link(port) == rtl837x_system::LINK_DOWN)
			m_early.push_back(e);
		else
			learn(e);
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
	};
	m_of.port_counts = [this](unsigned p, const of_controller::port_count &c) {
		for (int out = 0; out < 2; out++) {
			auto const &last = m_counts[p];
			if (!(m_counted >> p & 1))
				continue;		// what the switch had before rtlsim came isn't the chip's
			bool const anew = c.frames[out] < last.frames[out];	// the port was made anew
			m_sys.tables().passed(p, out, c.frames[out] - (anew ? 0 : last.frames[out]), c.bytes[out] - (anew ? 0 : last.bytes[out]));
		}
		m_counts[p] = c;
		m_counted |= 1u << p;
	};
}

void fabric::learn(const early &e)
{
	if (!m_sys.tables().learn(e.mac, e.vid, e.port))
		return;
	learned++;
	if (trace)
		fprintf(stderr, "FAB: learned %02x:%02x:%02x:%02x:%02x:%02x VLAN %u on port %u\n",
			e.mac[0], e.mac[1], e.mac[2], e.mac[3], e.mac[4], e.mac[5], e.vid, e.port);
}

void fabric::tick()
{
	m_rldp.trace = trace;
	m_rldp.tick();
	if (m_early.empty())
		return;
	auto const old = std::chrono::steady_clock::now() - std::chrono::milliseconds(250);
	std::erase_if(m_early, [&](const early &e) {
		if (m_sys.link(e.port) == rtl837x_system::LINK_DOWN)
			return e.at < old;
		learn(e);
		return true;
	});
	update();
}

std::vector<u32> fabric::inputs() const
{
	std::vector<u32> v;
	for (u16 r : s_inputs)
		v.push_back(m_sys.core().reg(r));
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


