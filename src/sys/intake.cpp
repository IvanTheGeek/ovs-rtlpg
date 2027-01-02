// intake.cpp - see intake.h.
#include "sys/intake.h"
#include "sys/rma.h"

enum : u16 {
	REG_INGRESS = 0x4e10, VLAN_CTRL = 0x4e14, VLAN_IGR_FLTR = 0x4e18, PVID_BASE = 0x4e1c,
	PORT_ISOLATION = 0x50c0, IGMP_PORT_CFG = 0x52a0, IPV4_PORT_MC_LM_ACT = 0x4f78,
	MSTP_STATES = 0x5310, L2_CTRL = 0x5350, RLDP_RLPP_CTRL = 0x106c,
};
enum : u32 { VLAN_VALID = 1u << 25, VLAN_CVLAN_FILTER = 0x4, IGMP_TRAP = 0x2a, L2_CTRL_LUT_IPMC_HASH = 1u << 3 };
static constexpr unsigned CPU_PORT = 9;

// The members of the multicast group that a frame is for, as the chip is told to look for it: by its IP address
// (then `ip` is the packet), or by its MAC and VLAN. Nothing if the table has no such group.
static const switch_tables::l2_entry *group_of(const switch_core &core, const switch_tables &tables, const u8 *f, const u8 *ip, u16 vid)
{
	bool const by_ip = core.reg(L2_CTRL) & L2_CTRL_LUT_IPMC_HASH;
	if (by_ip ? !ip : memcmp(f, "\x01\x00\x5e", 3))
		return nullptr;
	for (auto &e : tables.l2()) {
		if (!e.present || switch_tables::is_l3mc(e) != by_ip)
			continue;
		u8 mac[6], dip[4];
		u16 v;
		switch_tables::key(e, mac, &v);
		switch_tables::l3mc_dip(e, dip);
		if (by_ip ? !e.a && !memcmp(dip, ip + 16, 4) : v == vid && !memcmp(mac, f, 6))
			return &e;
	}
	return nullptr;
}

// Tables 2 and 3 of the flows, for the CPU
static bool for_cpu(const switch_core &core, const switch_tables &tables, unsigned port, const u8 *f, const u8 *ip, u16 vid)
{
	bool const may = core.reg(u16(PORT_ISOLATION + 4 * port)) >> CPU_PORT & 1;
	if (auto *group = group_of(core, tables, f, ip, vid))
		return may && switch_tables::l3mc_mask(*group) >> CPU_PORT & 1;
	unsigned const unknown = core.reg(IPV4_PORT_MC_LM_ACT) >> (2 * port) & 3;
	if (ip && (ip[16] & 0xf0) == 0xe0 && memcmp(ip + 16, "\xe0\x00\x00", 3) && (unknown == 1 || unknown == 2))
		return unknown == 2;		// 1 drop, 2 trap
	int const at = tables.lookup(f, vid);
	return may && (at < 0 || at == CPU_PORT);
}

intake take_in(const switch_core &core, const switch_tables &tables, unsigned port, const u8 *f)
{
	intake r;
	bool const tag = f[12] == 0x81 && f[13] == 0x00;
	u32 const pvids = core.reg(u16(PVID_BASE + (port >> 1) * 4));
	u16 const number = tag ? u16((f[14] << 8 | f[15]) & 0xfff) : 0;
	r.vid = number ? number : (port & 1 ? pvids >> 12 : pvids) & 0xfff;

	unsigned const state = core.reg(MSTP_STATES) >> (2 * port) & 3, types = core.reg(REG_INGRESS) >> (2 * port) & 3;
	bool const filter = core.reg(VLAN_CTRL) & VLAN_CVLAN_FILTER && core.reg(VLAN_IGR_FLTR) >> port & 1;
	u32 const vlan = tables.vlan(r.vid);
	bool const takes = types != (number ? 2 : 1) && (!filter || (vlan & VLAN_VALID && vlan >> port & 1));

	const u8 *type = f + (tag ? 16 : 12);
	if (core.reg(RLDP_RLPP_CTRL) & 1 && !memcmp(type, "\x88\x99\x23", 3))
		return r;
	r.learn = takes && state & 2;
	const u8 *ip = type[0] == 0x08 && type[1] == 0x00 ? type + 2 : nullptr;
	rma const fate = rma_fate(core, f, 60);
	if (fate != rma::FORWARD || (state != 3 && !memcmp(f, "\x01\x80\xc2\x00\x00\x00", 6)))
		r.cpu = r.as_is = fate != rma::DROP;
	else if (takes && ip && ip[9] == 2 && (core.reg(u16(IGMP_PORT_CFG + 4 * port)) & IGMP_TRAP) == IGMP_TRAP) {
		r.cpu = true;
		r.as_is = !tag;
	} else
		r.cpu = takes && state == 3 && for_cpu(core, tables, port, f, ip, r.vid);
	return r;
}
