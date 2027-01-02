// tables.h - the switch core's table engine: VLAN and L2 tables behind
// TBL_CTRL, the L2 flush and the MIB counter fetch.
//
// Semantics and entry layouts are RTLPlayground's test/hw_mock.c, ported, so
// the simulator and the firmware's host tests agree on them:
//   TBL_CTRL (0x5cac) = entry(31:16) type(15:8) cmd(7:0); cmd bit 0 executes
//   (cleared when done, at once), bit 1 writes. Type 3: the VLAN table, one
//   32-bit word per VID (DATA_IN_A in, L2_DATA_OUT_A out). Type 4: the L2
//   table, three words per entry (DATA_IN_A/B/C in, L2_DATA_OUT_A/B/C out),
//   looked up by MAC+VID or walked by index (method in TBL_DATA_0 bits 16:14,
//   clear in bit 18, for a read by index as well; found/index reported in
//   TBL_DATA_0 bits 13:0). A walk can be for entries of one kind alone.
//   The L2 table is 1024 buckets of 4 ways, an entry's index bucket << 2 |
//   way (tables.cpp, l2_bucket()): every entry has its own. One whose bucket
//   is full gets one of 64 more places, from index 0x1000 on, which
//   TBL_DATA_0 reports with bits 13 and 12 and the place in bits 5:0. When
//   those are taken, too, nothing more is learned.
//   Word B: bit 29 valid, bits 31:30 the low two port bits, 27:16 VID, 15:0
//   MAC octets 0-1. Word A: MAC octets 2-5. Word C: bit 16 static, bits 4:2 the
//   age, bits 1:0 the high port bits (multicast: bits 7:0 the member mask >> 2).
//   A dynamic entry with age 0 isn't valid: lookups and the fabric skip it, so
//   its frames flood (the firmware's L2 delete writes one).
#ifndef RTLSIM_TABLES_H
#define RTLSIM_TABLES_H

#include "sys/switch_core.h"

#include <array>
#include <vector>

class switch_tables
{
public:
	struct l2_entry {
		bool present = false;
		u16 idx = 0;
		u32 a = 0, b = 0, c = 0;
		unsigned quiet = 0;	// seconds without a frame from it (second())
		unsigned watch = 0;	// of how many more frames from it Open vSwitch is to tell (learn())
	};
	static constexpr int L2_MORE = 0x1000, L2_MAX = L2_MORE + 64;	// the index of the first of the 64 more, and all

	explicit switch_tables(switch_core &core);

	u32 vlan(u16 vid) const { return m_vlan[vid & 0xfff]; }
	const std::vector<l2_entry> &l2() const { return m_l2; }

	// An entry's fields (unicast: port 0-9; multicast: the member mask).
	static void key(const l2_entry &e, u8 mac[6], u16 *vid);
	static unsigned port(const l2_entry &e) { return ((e.b >> 30) & 0x3) | ((e.c & 0x3) << 2); }
	static bool is_static(const l2_entry &e) { return (e.c >> 16) & 1; }
	static bool aged_out(const l2_entry &e) { return !is_static(e) && !(e.c >> 2 & 7); }

	// An L3 multicast entry (IPMC_USES_L3MC): same TBL type 4, but valid on
	// word-B bit 28 (not 29), keyed on (SIP, DIP) with a member mask. See
	// doc/igmp-multicast.md for the layout. It shares the buckets with the
	// addresses, and the places behind them.
	static bool is_l3mc(const l2_entry &e) { return ((e.b >> 28) & 1) && !((e.b >> 29) & 1); }
	static unsigned l3mc_mask(const l2_entry &e) { return ((e.b >> 30) & 0x3) | ((e.c & 0xff) << 2); }
	static void l3mc_sip(const l2_entry &e, u8 ip[4])
	{
		ip[0] = e.a >> 24; ip[1] = e.a >> 16; ip[2] = e.a >> 8; ip[3] = e.a;
	}
	static void l3mc_dip(const l2_entry &e, u8 ip[4])
	{
		ip[0] = 0xe0 | ((e.b >> 24) & 0xf); ip[1] = e.b >> 16; ip[2] = e.b >> 8; ip[3] = e.b;
	}
	// The port a unicast MAC is at in a VLAN, or -1.
	int lookup(const u8 mac[6], u16 vid) const;
	// How many addresses the chip has learned on the ports in mask. It shows
	// that for each port (0x53ac + 4 * port) and for all (0x537c). On an RTL8373
	// a port's count was the L2 table's, without the static ones, and they added
	// up to that of all (RTLPlayground, pull request 565).
	u32 learned(u16 mask) const;
	// Hardware learning: a dynamic entry for the source of a frame from
	// `port`, unless a static one has the MAC. False if nothing changed.
	// Open vSwitch tells only of a frame whose sender isn't known on its port.
	// That is too little when a loop brings a frame in at a second port: it is
	// there before the rules have the first, and passes by the old ones, but the
	// address belongs where the last one came in. So once it has moved, each
	// frame from it is told of, until this many in a row came in at one port, or
	// at ports of one trunk group.
	static constexpr unsigned WATCH = 100;
	bool learn(const u8 mac[6], u16 vid, unsigned port);
	// Ageing: drops the dynamic entry if it still says `port`.
	bool age_out(const u8 mac[6], u16 vid, unsigned port);
	// Drops the entries of the ports in mask: when the firmware flushes them,
	// and when a port loses its link, the learned ones. That a chip does the
	// latter by itself was seen on an RTL8373, whose count of a port's
	// addresses went to 0 as the port went down (RTLPlayground, 706dea6),
	// and on an RTL8372. In Realtek's driver, bit 4 of L2_CTRL (0x5350,
	// LINKDOWN_AGEOUT) turns it off; it was 0 on the RTL8372.
	void flush(u16 mask, bool dynamic_only);
	// Ageing on the ports that Open vSwitch doesn't have, whose flows do it for
	// the others (fabric/fabric.h): second() comes once a second of the
	// firmware's time, and a dynamic entry on one of these ports goes when no
	// frame has come from it for ageing_s of them, with 0 never. On the chip its
	// age falls by one in every seventh of that time.
	u16 ageing_ports = 0;
	unsigned ageing_s = 300;
	void second();
	// Bumped by every change to the VLAN or L2 table; moves instead by one that
	// can wait (fabric::update()): a watched address is at another port.
	u64 version = 0, moves = 0;
	// A table command that takes time (control mode's reg busy 5cac 1 <n>):
	// after a write to TBL_CTRL with execute set, the next busy_reads reads
	// of TBL_CTRL return execute still set, and the command is done at the
	// read after them, with the inputs (TBL_DATA_0, DATA_IN_A-C) it was
	// started with: until then the outputs keep their old contents. A
	// command written while one is busy is dropped (reported, table-busy).
	// 0: done at once, as it was.
	unsigned busy_reads = 0;
	// Every stale_flush'th flush takes the ports that L2_FLUSH_CTRL had before
	// the write that starts it (--stale-flush; reported, stale-flush). An
	// RTL8372 does that now and then when the ports and the execute bit come in
	// one write: with spanning tree, in 15 of 57 tries, and in none of 187 with
	// the ports written first. 0: never.
	unsigned stale_flush = 0;
	// A chip reset: no VLAN, address or group is left, nor a command under way.
	void restart();
	// The counters a port has (0x0f60, STAT_GET): what set_counter() put there,
	// and what passed() counted since the start: frames that came in or went
	// out, and their bytes, without the FCS. Which index holds what is from
	// RTLPlayground's web page (html/app.js; its doc/api.md counts on wrongly
	// after 38), and was measured on an RTL8372 with 400 pings of known sizes
	// each way: the octets have the FCS in them, the flexible sets hold every
	// frame (of up to 9018 bytes at least), all go out by queue 0, and the
	// chip's own PHYs count the same (the PHY in a module doesn't, so one beside
	// the chip won't either). Which frames were unicast, multicast or broadcast,
	// and their sizes, passed() isn't told: those read 0.
	// A port has this many, and on the RTL8372 the next port's follow: what was
	// read there as the 53rd to the 55th of each port were the first three of the
	// next one.
	static constexpr unsigned PORT_COUNTERS = 52;
	void set_counter(unsigned port, unsigned counter, u64 v) { m_counters[port & 15].set[counter] = v; }
	void passed(unsigned port, bool out, u64 frames, u64 bytes)
	{
		m_counters[port & 15].passed[out].frames += frames;
		m_counters[port & 15].passed[out].bytes += bytes;
	}
	// A chip reset does this: after a firmware update an RTL8372's port had
	// counted 113 frames in 563 s and 64 more in the next 315 s, though the last
	// power cut was over two hours back and frames had passed since.
	void clear_counters() { for (auto &c : m_counters) c = {}; }
	u16 phys = 0;			// the ports with a PHY in the chip

private:
	u64 counted(unsigned port, u8 counter) const;
	void table_exec(u32 ctrl);
	void table_done();
	struct {
		bool on = false;
		unsigned left = 0;
		u32 ctrl = 0, in[4] = {};
	} m_busy;
	void flush_exec(u32 ctrl);
	u64 m_flushes = 0;
	void stat_exec(u32 v);
	void l2_out(const l2_entry *e, u16 idx);
	l2_entry *l2_find(const u8 mac[6], u16 vid);
	const l2_entry *l2_find(const u8 mac[6], u16 vid) const { return const_cast<switch_tables *>(this)->l2_find(mac, vid); }
	l2_entry *l3mc_find(u32 a, u32 b);
	l2_entry *l2_free();
	l2_entry *l2_place(u32 a, u32 b);
	void l2_sort();

	switch_core &m_core;
	std::array<u32, 4096> m_vlan{};
	std::vector<l2_entry> m_l2;
	struct port_counters {
		u64 set[PORT_COUNTERS] = {};
		struct { u64 frames = 0, bytes = 0; } passed[2];	// in, out
	} m_counters[16];
};

#endif
