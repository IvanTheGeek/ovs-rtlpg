// fabric.cpp - see fabric.h.
#include "fabric/fabric.h"
#include "sys/trunk.h"

#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <utility>

using namespace std::chrono_literals;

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
		early e{port, u16(((f[14] << 8) | f[15]) & 0xfff), {}};
		std::copy(f + 6, f + 12, e.mac.begin());
		std::erase_if(m_early, [&](auto const &kept) { return kept.first.vid == e.vid && kept.first.mac == e.mac; });
		if (!(m_sys.links() & trunk_ports(m_sys.core(), port))) {
			auto const now = std::chrono::steady_clock::now();
			m_early[e] = now + (now - m_sys.link_lost(port) < 100ms ? 250ms : 10000ms);
		} else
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
	m_of.port_counts = [this](unsigned p, const of_controller::port_count &c, bool shut) {
		for (int out = 0; out < 2; out++) {
			auto const &last = m_counts[p];
			if (!(m_counted >> p & 1) || (shut && !out))
				continue;		// what the switch had before rtlsim came isn't the chip's, nor what came to a port that is down
			bool const anew = c.frames[out] < last.frames[out];	// the port was made anew
			m_sys.tables().passed(p, out, c.frames[out] - (anew ? 0 : last.frames[out]), c.bytes[out] - (anew ? 0 : last.bytes[out]));
		}
		m_counts[p] = c;
		m_counted |= 1u << p;
	};
}

void fabric::learn(const early &e)
{
	if (!(m_sys.core().reg(0x5310) >> (2 * e.port) & 2))
		return;		// neither forwarding nor learning, by now: it came in by the old flows
	if (!m_sys.tables().learn(e.mac.data(), e.vid, e.port))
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
	auto const now = std::chrono::steady_clock::now();
	std::erase_if(m_early, [&](auto const &kept) {
		auto const &[e, until] = kept;
		if (m_sys.link(e.port) == rtl837x_system::LINK_DOWN)
			return until < now;
		learn(e);
		return true;
	});
	update();
}

std::vector<u32> fabric::inputs() const
{
	std::vector<u32> v;
	for (auto &i : s_inputs)
		for (unsigned k = 0; k < i.n; k++)
			v.push_back(m_sys.core().reg(u16(i.reg + k * i.step)));
	v.push_back(m_sys.links());
	v.push_back(m_sys.deaf());
	v.push_back(m_cfg.later);
	return v;
}

// The ports that are forwarding, in MSTP_STATES
static u16 forwarding(const switch_core &core)
{
	u16 v = 0;
	for (unsigned p = 0; p < 9; p++)
		v |= u16((core.reg(0x5310) >> (2 * p) & 3) == 3) << p;
	return v;
}

void fabric::update()
{
	auto const now = clock::now();
	auto const ask = [&] {
		m_question = m_of.ask();
		m_next = now + 1ms;
	};
	u16 const open = forwarding(m_sys.core());
	bool const shuts = m_open & ~open;
	if (shuts)
		m_answers = 11;		// that it has the flows, and ten more
	else if (m_answers && now >= m_next && m_of.answered(m_question) && --m_answers)
		ask();
	m_cfg.later = m_answers ? open & ~m_open : 0;
	std::vector<u32> in = inputs();
	auto const &t = m_sys.tables();
	if (t.moves != m_moves && !m_waits)
		m_waits = now + 5ms;
	if (in != m_last || t.version != m_version || (m_waits && now >= *m_waits)) {
		m_last = std::move(in);
		m_version = t.version;
		m_moves = t.moves;
		m_waits.reset();
		m_of.set_flows(compile_flows(m_sys.core(), m_sys.tables(), m_sys.board_info(), m_sys.links(), m_sys.deaf(), m_cfg));
		if (shuts)
			ask();
		m_open = open & ~m_cfg.later;
		compiles++;
	}
	if (!m_answers)
		for (auto &[port, frame] : std::exchange(m_waiting, {}))
			m_of.packet_out(port, frame);
}

void fabric::send(unsigned port, const std::vector<u8> &frame)
{
	// it may have shut a port since the last update()
	if (m_answers || m_open & ~forwarding(m_sys.core()) || !m_waiting.empty())
		m_waiting.emplace_back(port, frame);
	else
		m_of.packet_out(port, frame);
}


