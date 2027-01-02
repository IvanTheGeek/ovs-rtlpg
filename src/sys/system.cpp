// system.cpp - see system.h.
#include "sys/system.h"
#include "sys/intake.h"
#include "sys/report.h"
#include "sys/trunk.h"

#include <bit>
#include <sstream>

static constexpr u32 COMMON_LEN = 0x3ffe;	// imagebuilder: bank 0 is 0x0000-0x3ffd
static constexpr u32 XRAM_LEN = 0xc000;		// --xram-size 49151
static constexpr u8 SFR_MAP_FLASH = 0x97;	// MAP_FLASH_PAGE_TO_XDATA
// SFR_BANK_RET: a stack of banks, not a byte (inferred, not measured). The
// vendor firmware's bank trampolines keep the caller's bank only here (mov
// 0xbb,0x96 ... mov 0x96,0xbb), never on the CPU stack, and the managed
// POE-2G040210GSM image nests banked calls 6 deep; as a byte, its fourth
// nested return restores the wrong bank and the runtime falls back to 0.
// Code that doesn't nest (RTLPlayground never reads it) sees a plain byte.
static constexpr u8 SFR_BANK_RET = 0xbb;
static constexpr unsigned BANK_RET_DEPTH = 32;	// a guess; the managed image needs 6

// SDS_MODES has a mode of 5 bits for each SerDes, by which the chip reaches what
// has no PHY in it: 0 is port 3's, or an RTL8373's RTL8224's, and 1 is port 8's
// (RTLPlayground's sds_pcs_config())
static constexpr u16 SDS_MODES = 0x7b20;
static constexpr u32 SDS_START = 0x00000bff;	// out of reset: both are off
static constexpr u32 SDS_MODE = 0x1f;		// a mode's bits, and the one that is off
static constexpr unsigned sds_shift(unsigned phys_port) { return phys_port == 8 ? 5 : 0; }
// A front port's register with which the MAC's link is forced, 4 on for each:
// bit 0 forces it, bit 1 is whether it is up
static constexpr u16 MAC_FORCE = 0x6344;
static constexpr bool forces_down(u32 v) { return (v & 3) == 1; }
// The PHYs in the switch chip itself. An RTL8373's ports 0 to 3 have theirs in
// an RTL8224, and on any board 3 and 8 can have one in a chip of its own.
static constexpr u16 OWN_PHYS = 0x0f0, RTL8224_PHYS = 0x00f;

rtl837x_system::rtl837x_system(std::unique_ptr<flash_controller> flash, const board &b)
	: m_cpu(125000000), m_flash(std::move(flash)), m_board(b),
	  m_code_ram(0x4000, 0xff), m_xdata(0x10000, 0)
{
	m_tables.phys = m_id.rtl8373 ? 0x0ff : 0x0f0;
	seed_chip();
	model_links();
	model_cages();
	for (unsigned p = 0; p < 9; p++)	// not the CPU port's, whose link the firmware forces up
		m_core.on_write(MAC_FORCE + 4 * p, [this, p](u32 v) { return force_mac(p, v); });
	model_gpio();
	model_pse();
	model_code_ram_load();
	model_trunks();
	m_cpu.start();
	m_cpu.space(AS_PROGRAM).set_external([this](offs_t a) { return code_read(a, true); }, [](offs_t, u8) {});
	m_cpu.space(AS_DATA).set_external([this](offs_t a) { return xdata_r(a, true); }, [this](offs_t a, u8 d) { xdata_w(a, d); });
	m_cpu.space(rtl837x_cpu::SPACE_SFR).set_external([this](offs_t a) { return sfr_r(a); }, [this](offs_t a, u8 d) { sfr_w(a, d); });
	m_cpu.sfr_read = [this](u8 a) { return sfr_r(a); };
	m_cpu.sfr_write = [this](u8 a, u8 d) {
		if (a == rtl837x_cpu::SFR_PSBANK)
			map_code_pages();
		else
			sfr_w(a, d);
	};
	m_cpu.uart_tx = [this](u8 c) { fputc(c, uart_out); if (c == '\n') { uart_lines++; fflush(uart_out); } };
	m_core.soc_reset = [this]() { m_reset_pending = true; };
	m_core.on_write(0x6040, [this](u32 v) { m_clock_set = true; return v; });	// HW_CONF: setup_clock()
	m_core.written = [this](u16 a, u32 v) {	// early_reset_hang: the write that ends the switch init
		if (switch_init_mask && a == switch_init_reg && (v & switch_init_mask) == switch_init_mask)
			m_switch_init = true;
		if (a >= 0x3c && a <= 0x50)	// a GPIO pin's level or direction
			rtl8224_pin();
	};
	m_flash->now = [this]() { return m_cpu.cycles_total; };
	m_flash->on_busy = [this]() {
		if (!flash_busy_check)
			return;
		m_window_off = true;		// fetches from the window come through code_read()
		map_code_pages();
	};
	m_core.pc = [this]() { return m_cpu.pc(); };
	m_nic.xdata_r = [this](u16 a) { return xdata_r(a); };
	m_nic.xdata_w = [this](u16 a, u8 d) { xdata_w(a, d); };
	m_nic.irq = [this](bool level) { m_cpu.set_int1(level); };
	m_nic.busy = [this]() { return m_cpu.busy_cycles; };
	m_dasm = m_cpu.disassembler();
	for (int op = 0; op < 256; op++) {
		std::ostringstream o;
		util::disasm_interface::data_buffer b([op](offs_t a) -> u8 { return a == 0 ? op : 0; });
		m_len[op] = m_dasm->disassemble(o, 0, b, b) & util::disasm_interface::LENGTHMASK;
	}
	reset();
	m_core.keep_start();
}

// A chip reset (chip_reset) reloads the common code and restarts the CPU. Every
// reset boots, unless early_reset_hang holds the CPU after it.
void rtl837x_system::reset(bool chip_reset)
{
	m_clock_set = false;
	std::fill(m_code_ram.begin(), m_code_ram.end(), 0xff);
	for (u32 i = 0; i < COMMON_LEN && 2 + i < m_flash->size(); i++)
		m_code_ram[i] = m_flash->byte(2 + i);
	m_map_flash = 1;
	m_bank_ret.clear();
	m_nic.reset();
	m_cpu.reset();
	m_cpu.cov_region = 0;		// the common code as the flash has it
	m_cpu.code_load_pending = false;
	m_cpu.code_loaded = false;
	m_halted = false;
	map_code_pages();
}

// Identity registers (rtlplayground.c main(), boot.c rtl8373_revision()):
// CHIP_ID bits 23:16 0x73 for an RTL8373, bits 15:8 0x70 for an N part;
// CHIP_INFO bits 15:8 read the revision while bits 0x000a0000 are set.
void rtl837x_system::seed_chip()
{
	m_core.set_reg(0x0004, 0x83000000 | ((m_id.rtl8373 ? 0x73u : 0x72u) << 16) | (m_id.n_variant ? 0x7000 : 0));
	m_core.set_reg(0x0010, m_id.uuid);
	m_core.set_reg(0x0014, m_id.lot_no);
	// Reset values measured on the 8x (RTL8373): MSTP_STATES all forwarding;
	// EXT_CPU_CTRL naming no port, so that a trap goes nowhere, and LACP's
	// frames dropped (sys/rma.h; what else its register holds isn't known);
	// the RLDP block (loop detection) off, compare-ID on, 8/8 retries,
	// 2000/2000 ms periods, every port probing.
	m_core.set_reg(0x5310, 0x000fffff);
	m_core.set_reg(0x6724, 0x0000000f);
	m_core.set_reg(0x4ed4, 0x00000020);
	m_core.set_reg(0x106c, 0x00000004);
	m_core.set_reg(0x1070, 0x00000808);
	m_core.set_reg(0x1074, 0x07d007d0);
	m_core.set_reg(0x1078, 0x000003ff);
	// MAC_L2_PORT_MAX_LEN (0x1250 + port << 8): measured on the 4+2 (RTL8372,
	// ca29f41, no mtu in its config): 1250 and 1b50 read 0x0fffffff, `mtu show`
	// 0x3fff (16383) on every port; the 8x (RTL8373) not yet read
	for (u16 p = 0; p < 10; p++)
		m_core.set_reg(u16(0x1250 + (p << 8)), 0x0fffffff);
	// Bandwidth control off (IGBW_PORT_CTRL 0x4c18 + 4p, EGBW_PORT_CTRL 0x1c34 +
	// 0x400p: the rate field all ones, the enable bit 20 clear, as the old
	// `bw ... off` wrote) and every meter's burst 0x2000 (0x5df0 + 4m,
	// doc/storm_control.md): unconfirmed, P8 silicon read (RTLPlayground P4-6)
	for (u16 p = 0; p < 9; p++) {
		m_core.set_reg(u16(0x4c18 + (p << 2)), 0x000fffff);
		m_core.set_reg(u16(0x1c34 + (p << 10)), 0x000fffff);
	}
	for (u16 m = 0; m < 64; m++)
		m_core.set_reg(u16(0x5df0 + (m << 2)), 0x00002000);
	// LOOP_STATE and LEAVE_LOOP_STATE latch; a 1 written clears its bit
	for (u16 r : {u16(0x108c), u16(0x1094)})
		m_core.on_write(r, [this, r](u32 v) { return m_core.reg(r) & ~v; });
	u8 rev = m_id.revision;
	m_core.on_read(0x000c, [rev](u32 v) { return (v & 0xa0000) == 0xa0000 ? (v & ~0xff00u) | (u32(rev) << 8) : v; });
}

// What a copper port and its other end can link at, a bit each. Of those that
// both offer the best wins, as IEEE 802.3 ranks them: 10M half and full duplex,
// 100M half and full, 1G, 2.5G, 5G and 10G, these at full duplex only. The
// speeds are LINKS's codes, below.
static constexpr struct { u8 speed, full; } OFFERS[] = {{0, 0}, {0, 1}, {1, 0}, {1, 1}, {2, 1}, {5, 1}, {6, 1}, {4, 1}};
static constexpr u8 HALVES = 0x05, UP_TO_100M = 0x0f, UP_TO_2G5 = 0x3f;
static constexpr u8 UP_TO[] = {0x03, UP_TO_100M, 0x1f, 0, 0xff, UP_TO_2G5, 0x7f};	// by speed code
static constexpr u8 ONLY_100M = 0x08, ONLY_1G = 0x10, ONLY_2G5 = 0x20, ONLY_10G = 0x80;
static constexpr u8 ONLY[] = {0x02, ONLY_100M, ONLY_1G, 0, ONLY_10G, ONLY_2G5, 0x40};	// by speed code

// What a port's PHY is set to offer, by the registers that RTLPlayground writes
// for port N speed and duplex (phy_set_speed()): 0x10 in MMD 7 has 10M and
// 100M, 0xa412 in MMD 31 1G, and 0x20 in MMD 7 the rest. A 2.5G PHY has no more
// than that, whatever it is told.
u8 rtl837x_system::offer(u8 p) const
{
	u16 const low = m_core.phy(p, 7, 0x10), gig = m_core.phy(p, 31, 0xa412), high = m_core.phy(p, 7, 0x20);
	return ((low >> 5 & 0x0f) | (gig >> 5 & 0x10) | (high >> 2 & 0x60) | (high >> 5 & 0x80)) & (m_10g >> p & 1 ? 0xff : UP_TO_2G5);
}

// The firmware has written one of the registers that start and stop a PHY's
// negotiation. An offer counts from when it starts: the PHY comes on (bit 11
// clears, of 0xa610 or of 0xa400 in MMD 31), negotiation does (bit 12 of 0 in
// MMD 7 and of 0xa400), or it starts anew (bit 9 of either, which clears
// itself). The link goes then, and is back at the best that both ends offer:
// port N 1g and port N 100m did so (RTLPlayground's issue 116), and a port set
// to 100M full linked at that, by the card at the other end, too. With nothing
// in common there is none. The firmware switches a PHY off for a port that is
// disabled, for all of them for a moment as it starts (rtl837x_init.c), and by
// 0xa400 for a second before a cable test, whose link goes and comes back by it
// (its commit 4050555). With negotiation off the link stays as it is, as that
// commit saw at 1G; what a PHY does then at the speed that 0xa400 names isn't
// modelled. Nor is the time all this takes, 2 to 4 seconds on a real switch.
void rtl837x_system::negotiate(u8 p)
{
	u16 const an = m_core.phy(p, 7, 0), control = m_core.phy(p, 31, 0xa400);
	bool const off = (control | m_core.phy(p, 31, 0xa610)) & 0x0800 || m_held_phys >> p & 1, on = !off && (an & control & 0x1000);
	bool const anew = on && (((an | control) & 0x0200) || !(m_negotiating >> p & 1));
	m_core.set_phy(p, 7, 0, an & ~0x0200);
	m_core.set_phy(p, 31, 0xa400, control & ~0x0200);
	m_negotiating = (m_negotiating & ~(1u << p)) | u16(on) << p;
	if (!off && !anew)
		return;
	relink(p, [&] { m_offer[p] = off ? 0 : offer(p); });
	begin(p);
}

// These PHYs are reset: their registers are as at power-on. One that negotiates
// keeps its link, and offers by those registers when it negotiates anew. One
// that was off, or didn't negotiate, begins to.
void rtl837x_system::reset_phys(u16 phys)
{
	m_core.restart_phys(phys);
	for (u8 p = 0; p < 10; p++)
		if (m_copper & phys & 1u << p) {
			negotiate(p);
			phy_status(p);
		}
}

// Makes a change by which a port may lose its link or get one, and tells whom it
// concerns. A link that is there before and after it was gone in between.
void rtl837x_system::relink(unsigned p, const std::function<void()> &change)
{
	bool const was = link(p) != LINK_DOWN;
	int const down = ends_down(p);
	change();
	if (m_copper >> p & 1)
		phy_status(u8(p));
	if (was || link(p) != LINK_DOWN)
		link_changed(p, was);
	if (phy_switched && ends_down(p) != down)
		phy_switched(p);
}

// What a PHY says of its link, in the registers that RTLPlayground reads for
// port N show, state.port.N and LLDP. 0xa434 in MMD 31 has the link: Linux's
// RTL_PHYSR (drivers/net/phy/realtek). Bit 2 is the link, bit 3 full duplex,
// and bits 10:9 and 5:4 are the speed. Without a link the speed reads as none
// of them: an RTL8221B, read under Linux, had 0x1600 then, and 0x12dc at 2.5G.
// Its other bits (negotiation on, master, pause, crossover) aren't modelled and
// read 0. What the other end offers is in 0x13 of MMD 7 (10M and 100M), 0xa414
// of MMD 31 (1G) and 0x21 of MMD 7 (more), from 1G up only if the port offers
// some of that, too, as in RTLPlayground's issue 667, and nothing without a
// link, as in its issue 635. 0x13's upper bits (it was heard, and more pages
// follow) are as in its issue 489. The other end offers no pause and no EEE.
// The PHY knows nothing of a link that the MAC forces down, and says what it has.
void rtl837x_system::phy_status(u8 p)
{
	u8 const mine = m_link[p] == LINK_DOWN ? 0 : m_offer[p], both = mine & m_other[p];
	u8 const theirs = !both ? 0 : mine > UP_TO_100M ? m_other[p] : m_other[p] & UP_TO_100M;
	auto const best = OFFERS[both ? std::bit_width(both) - 1 : 0];
	m_core.set_phy(p, 31, 0xa434, both ? (best.speed & 0xc) << 7 | (best.speed & 3) << 4 | best.full << 3 | 0x0004 : 0x0600);
	m_core.set_phy(p, 7, 0x13, both ? (m_other[p] > UP_TO_100M ? 0xd001 : 0x4001) | (theirs & 0x0f) << 5 : 0);
	m_core.set_phy(p, 31, 0xa414, (theirs & 0x10) << 7);
	m_core.set_phy(p, 7, 0x21, (theirs & 0x60) | (theirs & 0x80) << 4);
}

// Link registers (rtl837x_port.c, rtlplayground.c check_links()):
// LINKS_STS 0x63e8 has link-up bits, physical ports 0-7 at bits 16-23 and
// 8-9 at bits 8-9; LINKS 0x63f0 a 4-bit speed code per port 0-7 (port i at
// bits 4i+3..4i), LINKS_89 0x63f4 the same for ports 8-9.
// ISR_INT_PORT_LINK_CHG 0x5f88 latches a link change, bit = physical port,
// and a 1 written clears its bit. The firmware reads it on each link
// interrupt, and once a second without one, then writes 0x3ff: as plain
// storage it read back 0x3ff, every port bounced, each time - which expired
// every LACP port (lacp_link_change()) once a second.
void rtl837x_system::model_links()
{
	for (auto &p : m_board.ports) {
		m_copper |= 1u << p.phys;
		m_10g |= u16(p.is_10g) << p.phys;
	}
	std::fill_n(m_other, 10, UP_TO[2]);
	for (auto &c : m_board.sfp) {
		m_copper &= ~(1u << c.phys);
		m_cages |= 1u << c.phys;
		m_other[c.phys] = 0;
	}
	// Out of reset a PHY negotiates and offers all it can: 0, 0x10 and 0x20 of
	// MMD 7 and 0xa400 as an RTL8372N's port had them that nobody had set
	// (RTLPlayground's issue 635), 0x20 of a 10G PHY as an RTL8261BE has it
	// (its commit dbcfccf), and 1G with them, though its register wasn't read.
	for (u8 p = 0; p < 10; p++)
		if (m_copper >> p & 1) {
			m_core.set_phy(p, 7, 0x10, 0x15e1);
			m_core.set_phy(p, 7, 0x20, m_10g >> p & 1 ? 0x7181 : 0x6081);
			m_core.set_phy(p, 31, 0xa412, 0x0200);
			m_core.set_phy(p, 31, 0xa400, 0x1140);
			m_core.set_phy(p, 7, 0, 0x3000);
			negotiate(p);
			phy_status(p);
		}
	m_core.phy_written = [this](u8 p, u8 mmd, u16 reg) {
		if ((m_copper >> p & 1) && (mmd == 7 ? reg == 0 : mmd == 31 && (reg == 0xa400 || reg == 0xa610)))
			negotiate(p);
	};
	m_core.on_write(0x5f88, [this](u32 v) { return m_core.reg(0x5f88) & ~v; });
	m_core.on_read(0x63e8, [this](u32 v) {
		u32 const up = links();
		return (v & ~0x00ff0300u) | (up & 0xff) << 16 | (up & 0x300);
	});
	m_core.on_read(0x63f0, [this](u32) {
		u32 v = 0;
		for (unsigned i = 0; i < 8; i++)
			v |= u32(link(i) == LINK_DOWN ? 0 : link(i) & 0xf) << (4 * i);
		return v;
	});
	m_core.on_read(0x63f4, [this](u32) {
		u32 v = 0;
		for (unsigned i = 8; i < 10; i++)
			v |= u32(link(i) == LINK_DOWN ? 0 : link(i) & 0xf) << (4 * (i - 8));
		return v;
	});
}

// GPIO (rtl837x_pins.c): DIRECTION bit set = output. The INPUT registers
// read the output latch for outputs and the outside level for inputs.
void rtl837x_system::model_gpio()
{
	for (int half = 0; half < 2; half++) {
		u16 const in = half ? 0x48 : 0x44, out = half ? 0x40 : 0x3c, dir = half ? 0x50 : 0x4c;
		m_core.on_read(in, [this, half, out, dir](u32) {
			u32 const d = m_core.reg(dir);
			u32 const ext = u32(m_gpio_ext >> (32 * half));
			return (m_core.reg(out) & d) | (ext & ~d);
		});
	}
}

// An RTL8224 is in reset while a pin of its own is low. The firmware pulls that
// down for a moment as it starts, if its machine file names the pin
// (RTLPlayground's hardware_reset_external_phys()): with that an RTL8224 had
// forgotten after a restart what a port was told to offer, and without it had
// not (its pull request 1185). The four ports have no link meanwhile, and begin
// anew. On a real switch the chip takes a while to answer again; not here.
void rtl837x_system::rtl8224_pin()
{
	u8 const pin = m_board.rtl8224_reset;
	if (pin > 63)
		return;
	u16 const out = pin < 32 ? 0x3c : 0x40, dir = pin < 32 ? 0x4c : 0x50;
	bool const low = m_core.reg(dir) & ~m_core.reg(out) & 1u << (pin & 31);
	if (low == (m_held_phys != 0))
		return;
	m_held_phys = low ? RTL8224_PHYS : 0;
	reset_phys(RTL8224_PHYS);
}

// The PoE controller on two GPIO pins, open drain: a pin is low while it is
// an output (DIRECTION bit set) with its latch 0, else pulled up. A write to
// the pins' OUTPUT or DIRECTION register gives the stub the lines; what it
// does to SDA is that pin's outside level.
void rtl837x_system::model_pse()
{
	if (!m_board.pse.present)
		return;
	m_pse = std::make_unique<rtl8238b>(m_board.pse.addr);
	u8 const sda = m_board.pse.sda, scl = m_board.pse.scl;
	for (int half = 0; half < 2; half++) {
		u16 const out = half ? 0x40 : 0x3c, dir = half ? 0x50 : 0x4c;
		if ((sda >> 5) != half && (scl >> 5) != half)
			continue;
		auto level = [this, half, out, dir](u8 pin, u16 reg, u32 v) {
			if ((pin >> 5) != half)
				return true;
			u32 const o = reg == out ? v : m_core.reg(out), d = reg == dir ? v : m_core.reg(dir);
			return !((d >> (pin & 31)) & 1) || ((o >> (pin & 31)) & 1);
		};
		for (u16 reg : {out, dir})
			m_core.on_write(reg, [this, reg, level, sda, scl](u32 v) {
				set_gpio(sda, m_pse->lines(level(scl, reg, v), level(sda, reg, v)));
				return v;
			});
	}
}

// Loading the common code RAM (0x0000-0x3fff) from software, as RTLPlayground's
// loader does (loader/loader_alias.c app_start()) to start an application:
// with HW_CONF (0x6040) bit 1 set, bits 3:2 pick a 4 KiB chunk, and a write
// to register 0x80b0 + 4 * i puts its data's low byte at chunk * 0x1000 + i.
// The loader reads it back with movc and jumps to 0, so it runs at once.
void rtl837x_system::model_code_ram_load()
{
	for (u32 i = 0; i < 0x1000; i++)
		m_core.on_write(u16(0x80b0 + 4 * i), [this, i](u32 v) {
			u32 const conf = m_core.reg(0x6040);
			if (conf & 0x02) {
				m_code_ram[((conf >> 2) & 3) * 0x1000 + i] = u8(v);
				m_cpu.code_load_pending = true;
			}
			return v;
		});
}

u16 rtl837x_system::links() const
{
	u16 up = 0;
	for (unsigned p = 0; p < 10; p++)
		up |= u16(link(p) != LINK_DOWN) << p;
	return up;
}

u16 rtl837x_system::linked() const
{
	u16 const up = links();
	u16 ports = 0;
	for (unsigned p = 0; p < 10; p++)
		ports |= u16(bool(up & trunk_ports(m_core, p))) << p;
	return ports;
}

void rtl837x_system::set_link(unsigned phys_port, int speed)
{
	if (phys_port >= 10 || m_link[phys_port] == speed)
		return;
	bool const was = link(phys_port) != LINK_DOWN;
	m_link[phys_port] = speed;
	model_los();
	if (speed != LINK_DOWN && !(m_told >> phys_port & 1))
		m_other[phys_port] = !(m_cages >> phys_port & 1) ? UP_TO[speed & 7] & (speed & HALF ? HALVES : 0xff)
			: speed == UNSAID ? 0 : ONLY[speed & 7];
	if (m_copper >> phys_port & 1)
		phy_status(u8(phys_port));
	if (was || link(phys_port) != LINK_DOWN)
		link_changed(phys_port, was);
}

int rtl837x_system::link(unsigned p) const
{
	if (p >= 10 || m_link[p] == LINK_DOWN || ends_down(p))
		return LINK_DOWN;
	return OFFERS[std::bit_width(unsigned(offered(p) & other_end(p))) - 1].speed;
}

// On an RTL8372 with a computer behind a copper module, SFP-10G-T, the port ran
// at 10G while the computer had 2.5G. With the SerDes off the port lost its link
// and the computer kept its own. With the MAC's link forced down for one of two
// cages with a DAC between them, the other noticed nothing, and it was back at
// once without the force. Forced up isn't modelled.
int rtl837x_system::ends_down(unsigned p) const
{
	if (!(offered(p) & other_end(p)))
		return (m_rj45 | m_told) >> p & 1 ? 1 : 2;
	return forces_down(m_core.reg(MAC_FORCE + 4 * p));
}

// What the port's PHY or SerDes has at its other side. For a copper module in a
// cage that is the module itself, at the speed it is made for. If its own PHY
// has nothing in common with the cable's other end it gives the port no link:
// assumed, as none was seen without one.
u8 rtl837x_system::other_end(unsigned p) const
{
	if (m_rj45 >> p & 1)
		return !(m_told >> p & 1) || m_other[p] & offers(p) ? m_module[p] : 0;
	return m_other[p] || m_told >> p & 1 ? m_other[p] : m_module[p];
}

// What the cable's other end hears. A copper module's PHY offers all up to the
// speed it is made for, and with the port's SerDes off as well: the computer
// behind one kept its link then.
u8 rtl837x_system::offers(unsigned p) const
{
	return m_rj45 >> p & 1 ? u8(2 * std::bit_floor(unsigned(m_module[p])) - 1) : offered(p);
}

void rtl837x_system::other_offers(unsigned p, u8 offers, bool begins)
{
	if (!begins && m_told >> p & 1 && m_other[p] == offers)
		return;			// an answer that is no news
	relink(p, [&] {
		m_told |= 1u << p;
		m_other[p] = offers;
	});
}

u16 rtl837x_system::deaf() const
{
	u16 v = 0;
	for (unsigned p = 0; p < 9; p++)
		v |= u16(ends_down(p) == 1) << p;
	return v;
}

u32 rtl837x_system::force_mac(unsigned p, u32 v)
{
	if (forces_down(v) != forces_down(m_core.reg(MAC_FORCE + 4 * p)))
		relink(p, [&] { m_core.set_reg(MAC_FORCE + 4 * p, v); });
	return v;
}

void rtl837x_system::link_changed(unsigned phys_port, bool was)
{
	if (link(phys_port) == LINK_DOWN)
		m_link_lost[phys_port] = std::chrono::steady_clock::now();
	// what its trunk group learned goes with the last link, for another speed, too: the link goes in between
	u16 const group = trunk_ports(m_core, phys_port);
	if (was && !(links() & group & ~(1u << phys_port)))
		forget(group);
	m_core.set_reg(0x5f88, m_core.reg(0x5f88) | (1u << phys_port));
	m_cpu.set_int0(true);		// the falling edge IT0 waits for; released after a slice
	m_int0_pulse = true;
}

// What these ports have learned goes, unless the firmware has the chip keep it (L2_CTRL, sys/tables.h).
void rtl837x_system::forget(u16 ports)
{
	if (!(m_core.reg(0x5350) & 0x10))
		m_tables.flush(ports, true);
}

// A port without a link that is taken out of its trunk group has lost the group's link, too, and with it what it learned
// (sys/trunk.h). So have those left behind without one when the last port that has it leaves.
void rtl837x_system::model_trunks()
{
	for (unsigned g = 0; g < TRUNKS; g++) {
		u16 const reg = u16(TRK_MBR_CTRL + 4 * g);
		m_core.on_write(reg, [this, reg](u32 v) {
			u16 const had = linked();
			m_core.set_reg(reg, v);
			forget(had & ~linked());
			return v;
		});
	}
}

// The speed of a SerDes's mode, by RTLPlayground's names for them (enum
// sds_modes, rtl837x_serdes.h). A mode has one line rate, at which it sends and
// for which it listens, so that is all it can link at: 1.25 GBd in SGMII and
// 1000BASE-X, 3.125 in the 2.5G kinds of both, 10.3125 in 10GBASE-R and
// USXGMII, and 125 MBd in 100BASE-FX. 0x1f is off, and no other mode is known.
static u8 speed_of(u32 mode)
{
	switch (mode) {
	case 0x02: case 0x04:
		return ONLY_1G;
	case 0x05:
		return ONLY_100M;
	case 0x12: case 0x16:
		return ONLY_2G5;
	case 0x0d: case 0x1a:
		return ONLY_10G;
	}
	return 0;
}

// The speed that a module is made for, by the rate in its EEPROM (SFF-8472, byte
// 12 of A0h, in units of 100 MBd). One that says none of them goes with any.
static u8 made_for(u8 rate)
{
	return rate >= 98 ? ONLY_10G : rate >= 25 && rate <= 32 ? ONLY_2G5 : rate >= 10 && rate <= 13 ? ONLY_1G : rate == 1 || rate == 2 ? ONLY_100M : 0xff;
}

// What a port can link at: a copper one at what its PHY offers, an SFP cage's
// with a module in it at the speed that the firmware has set its SerDes to, once
// it has read the module. It switches the SerDes off when the module goes. On an
// RTL8372 with a DAC between two cages, both had a link with both set to 1G, to
// 2.5G or to 10G. With one off, or one at 1G and the other at 10G, neither had.
// With one at 2.5G and the other at 10G that one had none, and the one at 10G
// took it for a link, for a second or for a minute, over which nothing came in:
// here it has none.
u8 rtl837x_system::offered(unsigned p) const
{
	if (m_cages >> p & 1)
		return m_module[p] ? speed_of(m_core.reg(SDS_MODES) >> sds_shift(p) & SDS_MODE) : 0;
	return m_copper >> p & 1 ? m_offer[p] : 0xff;	// or it isn't on this board
}

// A cage's link goes with any change of its SerDes's mode, and is back at once
// if the new one has the other end's speed: the second or two that it takes on a
// real switch isn't modelled. Out of reset both are off: 0xbff is what an
// RTL8372's register had (RTLPlayground's commit 51ed063, and the vendor
// firmware's first read in its howto_leds.md).
void rtl837x_system::model_cages()
{
	m_core.set_reg(SDS_MODES, SDS_START);
	m_core.on_write(SDS_MODES, [this](u32 v) { return cage_modes(v); });
}

// The link of a cage goes, or comes, with its own SerDes's mode
u32 rtl837x_system::cage_modes(u32 v)
{
	for (auto &c : m_board.sfp) {
		u32 const mode = SDS_MODE << sds_shift(c.phys), old = m_core.reg(SDS_MODES);
		if (!((old ^ v) & mode))
			continue;
		relink(c.phys, [&] { m_core.set_reg(SDS_MODES, (old & ~mode) | (v & mode)); });
		if (!(m_rj45 >> c.phys & 1))
			begin(c.phys);
	}
	return v;
}

bool rtl837x_system::set_sfp(unsigned slot, const std::vector<u8> &eeprom)
{
	board_sfp const *cp = m_board.cage(slot);
	if (!cp)
		return false;
	board_sfp const &c = *cp;
	bool const in = !eeprom.empty();
	std::vector<u8> a0, a2;
	if (in) {
		a0.assign(eeprom.begin(), eeprom.begin() + std::min<size_t>(eeprom.size(), 256));
		a0.resize(256, 0xff);
		if (eeprom.size() > 256)
			a2.assign(eeprom.begin() + 256, eeprom.begin() + std::min<size_t>(eeprom.size(), 512));
	}
	m_i2c.attach(c.i2c_bus, 0x50, a0);
	m_i2c.attach(c.i2c_bus, 0x51, a2);
	set_gpio(c.detect_gpio, !in);
	u8 const is = in ? made_for(a0[12]) : 0;
	bool const rj45 = in && a0[2] == 0x22;		// its connector (SFF-8472, SFF-8024)
	if (m_module[c.phys] != is || (m_rj45 >> c.phys & 1) != rj45)
		relink(c.phys, [&] {
			m_module[c.phys] = is;
			m_rj45 = u16((m_rj45 & ~(1u << c.phys)) | unsigned(rj45) << c.phys);
		});
	model_los();
	return true;
}

// LOS is high without light from the other end: no module, or no cable. It
// stayed low on an RTL8372 while the port's own SerDes was off.
void rtl837x_system::model_los()
{
	for (auto &c : m_board.sfp)
		if (c.los_gpio != board::NO_GPIO)
			set_gpio(c.los_gpio, !m_module[c.phys] || !cable(c.phys));
}

u32 rtl837x_system::code_flash_addr(u16 addr, u8 psbank) const
{
	u32 b = (psbank & 0x40) ? 1 : (psbank & 0x3f);
	return ((b - 1) * 0xc000u + addr) & (m_flash->size() - 1);
}

// Code fetches go straight to memory: the common code RAM, and the flash
// window of the current bank (re-mapped on every PSBANK write).
void rtl837x_system::map_code_pages()
{
	auto &prog = m_cpu.space(AS_PROGRAM);
	for (u32 page = 0; page < 0x40; page++)
		prog.set_fast_page(page, &m_code_ram[page << 8]);
	for (u32 page = 0x40; page < 0x100; page++) {
		u32 f = code_flash_addr(page << 8, m_cpu.psbank());
		prog.set_fast_page(page, f + 0x100 <= m_flash->size() && !m_window_off ? &m_flash->dev().mem[f] : nullptr);
	}
}

u8 rtl837x_system::code_read(u16 addr, bool cpu)
{
	if (addr < 0x4000)
		return m_code_ram[addr];
	u32 const f = code_flash_addr(addr, m_cpu.psbank());
	if (m_window_off)
		return busy_read(f, addr, true, cpu);
	return m_flash->byte(f);
}

// A read of the bank window while the window is off: 0x00 and a violation
// while the flash is busy; once it isn't, the window is back. 0x00 is what
// the 8x reads during a sector erase (64 of 64 spread bytes of a bank, two
// runs, by movc: doc/sched/silicon.md); the xdata window is taken to read
// the same, unmeasured.
static constexpr u8 BUSY_READ = 0x00;

u8 rtl837x_system::busy_read(u32 flash_addr, u16 addr, bool code, bool cpu)
{
	if (!m_flash->busy()) {
		m_window_off = false;
		map_code_pages();
		return m_flash->byte(flash_addr);
	}
	if (!cpu)
		return BUSY_READ;	// a look (a debugger, the halt check): no violation
	flash_busy_violations++;
	auto const &op = m_flash->last_op();
	if (op.start != m_reported_op) {
		m_reported_op = op.start;
		u16 const ppc = m_cpu.ppc();
		u8 const op0 = code_read(ppc);	// a look: 0x00 if it is in the window itself
		char const *what = !code ? "movx read" : op0 == 0x93 || op0 == 0x83 ? "movc" : "instruction fetch";
		u64 const now = m_flash->now();
		auto ms = [](u64 c) {
			char b[32];
			u64 const us = c * 4 / 125;	// 31.25 cycles a µs
			snprintf(b, sizeof b, "%llu.%03llu", (unsigned long long)(us / 1000), (unsigned long long)(us % 1000));
			return std::string(b);
		};
		char const *kind = op.kind == 'E' ? "sector erase" : op.kind == 'B' ? "block erase" : "page program";
		report("flash-busy", "flash busy (%s %06x, %s of %s ms left): %s of %04x (flash %06x) at pc=%04x psbank=%02x sp=%02x, t=%s ms",
		       kind, op.addr, ms(op.end - now).c_str(), ms(op.end - op.start).c_str(), what, addr, flash_addr, ppc,
		       m_cpu.psbank(), m_cpu.sp(), ms(now).c_str());
	}
	return BUSY_READ;
}

u8 rtl837x_system::xdata_r(offs_t a, bool cpu)
{
	a &= 0xffff;
	if (m_map_flash && a >= 0x4000 && a < 0xc000) {
		if (m_window_off)
			return busy_read(a, u16(a), false, cpu);
		return m_flash->byte(a);	// TODO: which flash address (open question)
	}
	return a < XRAM_LEN ? m_xdata[a] : 0xff;
}

void rtl837x_system::xdata_w(offs_t a, u8 d)
{
	a &= 0xffff;
	if (m_map_flash && a >= 0x4000 && a < 0xc000)
		return;
	if (a < XRAM_LEN)
		m_xdata[a] = d;
}

u8 rtl837x_system::sfr_r(u8 a)
{
	u8 v;
	if (flash_controller::owns(a))
		v = m_flash->sfr_r(a);
	else if (switch_core::owns(a))
		v = m_core.sfr_r(a);
	else if (cpu_nic::owns(a))
		v = m_nic.sfr_r(a);
	else if (a == SFR_MAP_FLASH)
		v = m_map_flash;
	else if (a == SFR_BANK_RET && !m_bank_ret.empty()) {
		v = m_bank_ret.back();
		m_bank_ret.pop_back();
	} else
		v = m_sfr[a];
	if (trace_sfr)
		fprintf(stderr, "SFR R %02x -> %02x  pc=%04x\n", a, v, m_cpu.pc());
	return v;
}

u8 rtl837x_system::peek_sfr(u8 a)
{
	if (a == SFR_BANK_RET && !m_bank_ret.empty())
		return m_bank_ret.back();
	return m_cpu.space(rtl837x_cpu::SPACE_SFR).read_byte(a);
}

void rtl837x_system::sfr_w(u8 a, u8 d)
{
	if (trace_sfr)
		fprintf(stderr, "SFR W %02x = %02x  pc=%04x\n", a, d, m_cpu.pc());
	if (flash_controller::owns(a)) {
		m_flash->sfr_w(a, d);
		return;
	}
	if (switch_core::owns(a)) {
		m_core.sfr_w(a, d);
		return;
	}
	if (cpu_nic::owns(a)) {
		m_nic.sfr_w(a, d);
		return;
	}
	if (a == SFR_MAP_FLASH) {
		m_map_flash = d & 1;
		return;
	}
	if (a == SFR_BANK_RET) {
		if (m_bank_ret.size() >= BANK_RET_DEPTH) {	// a write without its read: keep the newest
			if (!m_bank_ret_overflow)
				report("bank-ret", "rtlsim: SFR 0xbb bank stack deeper than %u at pc=%04x; dropping the oldest",
				       BANK_RET_DEPTH, m_cpu.pc());
			m_bank_ret_overflow = true;
			m_bank_ret.erase(m_bank_ret.begin());
		}
		m_bank_ret.push_back(d);
		m_sfr[a] = d;
		return;
	}
	if (!m_sfr_seen[a]) {
		m_sfr_seen[a] = true;
		if (!trace_sfr)
			report("unmodelled", "unmodelled SFR %02x written (%02x) at pc=%04x", a, d, m_cpu.pc());
	}
	m_sfr[a] = d;
}

void rtl837x_system::on_insn(offs_t pc)
{
	instructions++;
	if (bankcheck) {
		u8 const op = code_read(pc);
		u8 const bank = m_cpu.psbank();
		if (pc >= 0x4000)
			bankcheck->banked_pc(bank, pc);
		if (op == 0x93)		// movc a,@a+dptr
			bankcheck->movc_read(bank, pc, bank, u16(m_cpu.acc() + m_cpu.dptr()));
		else if (op == 0x83)	// movc a,@a+pc
			bankcheck->movc_read(bank, pc, bank, u16(m_cpu.acc() + pc + 1));
	}
	if (trace_insn && m_dasm) {
		std::ostringstream s;
		util::disasm_interface::data_buffer buf([this](offs_t a) { return code_read(a); });
		m_dasm->disassemble(s, pc, buf, buf);
		fprintf(stderr, "%02x:%04x  %s\n", m_cpu.psbank(), pc, s.str().c_str());
	}
}

bool rtl837x_system::at_halt()
{
	u16 pc = m_cpu.pc();
	return code_read(pc) == 0x80 && code_read(pc + 1) == 0xfe;
}

// It also puts the switch back to its start, so that nothing is left of the
// settings but what the firmware makes anew. Seen on an RTL8372, by four
// registers that its firmware writes on a command only: a port's longest frame
// (0x1250), the ports that a mirror copies (0x604c), a storm limit's rate
// (0x5cf0) and a trunk group's hash setting (0x4f48) all had their first values
// again. A VLAN was gone, too, and an address entered by hand, and a copper port
// that had been told to offer 100M alone offered everything. So the tables are
// empty, and the PHYs in the chip itself as at power-on; what else than the
// offer they had wasn't read. What stays is the flash and its controller, xdata,
// and a copper port's link: that switch still had one 0.8 s after a reset, and
// lost it as the firmware switched the PHY off for a moment. An SFP cage's goes
// at once. A PHY in another chip stays as it was set: an RTL8224's did, which
// has a reset of its own (rtl8224_pin()).
void rtl837x_system::chip_reset()
{
	u16 const pc = m_cpu.pc();
	u8 const bank = m_cpu.psbank();
	bool const app = m_cpu.code_loaded;	// software loaded the code running: the application
	resets++;
	cage_modes(SDS_START);
	for (unsigned p = 0; p < 9; p++)
		force_mac(p, 0);
	reset_phys(OWN_PHYS);
	m_core.restart();
	rtl8224_pin();			// an input again, and up
	m_tables.restart();
	m_tables.clear_counters();
	if (m_pse)
		m_pse->lines(true, true);	// the pins to it are inputs again, and both lines up
	reset(true);
	if (!early_reset_hang || !switch_init_mask || !app || m_switch_init || m_held)
		return;
	m_held = true;
	u64 const us = m_flash->now() * 4 / 125;	// firmware time, 31.25 cycles a µs
	report("early-reset", "early reset: chip reset by the application at pc=%04x psbank=%02x, t=%llu.%03llu ms, "
		"before the switch init since power-on (no write of %04x with %08x set): the chip hangs until "
		"a power cycle, as an RTL8373 was seen to",
		pc, bank, (unsigned long long)(us / 1000), (unsigned long long)(us % 1000), switch_init_reg, switch_init_mask);
}

bool rtl837x_system::arrive(unsigned p, const u8 *frame, size_t n)
{
	if (n < 14)
		return false;
	std::vector<u8> f(frame, frame + n);
	f.resize(std::max<size_t>(n, 60));		// on a cable none is shorter
	intake const in = take_in(m_core, m_tables, p, f.data());
	if (in.learn)
		m_tables.learn(&f[6], in.vid, p);
	if (!in.cpu && m_nic.trace)
		fprintf(stderr, "NIC RX p%u %zuB dropped: not for the CPU (sys/intake.h)\n", p, f.size());
	return in.cpu && !m_held && m_nic.receive(p, f.data(), f.size(), in.as_is);
}

bool rtl837x_system::run(int cycles)
{
	if (m_halted)
		return false;
	if (m_held) {
		// the CPU never runs again; firmware time goes on (to the slice's end)
		m_cpu.cycles_total += cycles;
		m_cpu.idle_skipped += cycles;
		this->cycles += cycles;
		return true;
	}
	m_cpu.m_insn_hook = (trace_insn || bankcheck) ? std::function<void(offs_t)>([this](offs_t pc) { on_insn(pc); }) : nullptr;
	int left = cycles;
	while (left > 0 && !m_halted && !m_cpu.stopped) {
		u64 const before = m_cpu.cycles_total;
		int n = m_cpu.run(std::min(left, 256));
		left -= n;
		this->cycles += n;
		if (slice && (slice_phase + before) / slice == (slice_phase + m_cpu.cycles_total) / slice)
			continue;
		if (!m_rx.empty() && m_cpu.uart_rx(m_rx.front()))
			m_rx.pop_front();
		if (m_int0_pulse) {
			m_int0_pulse = false;
			m_cpu.set_int0(false);
		}
		if (m_reset_pending) {
			m_reset_pending = false;
			if (trace_reset)
				fprintf(stderr, "rtlsim: chip reset %llu at pc 0x%04x, after %llu UART lines, %s setup_clock()\n",
					(unsigned long long)resets + 1, m_cpu.pc(), (unsigned long long)uart_lines,
					m_clock_set ? "after" : "before");
			chip_reset();
			if (m_held)
				break;
		}
		if (stop_on_halt && at_halt())
			m_halted = true;
	}
	for (; m_seconds < this->cycles / SECOND; m_seconds++)
		m_tables.second();
	return !m_halted;
}
