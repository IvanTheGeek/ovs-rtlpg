// system.h - the RTL837x around its 8051: flash, code banking, xdata, and
// the SFR bus to the flash controller, the switch core and the CPU port's NIC.
//
// Code memory, as RTLPlayground's imagebuilder lays out the image: the flash
// starts with a 2-byte header, then the common code (CPU 0x0000-0x3ffd at
// flash 0x0002), which reset copies to code RAM as the boot ROM does. CPU
// 0x4000-0xffff is a window into the flash chosen by PSBANK, by the rule in
// RTLPlayground's test/test_loader.c: bank b = PSBANK (1 if bit 6 is set),
// flash address ((b-1)*0xc000 + addr) modulo the chip size; PSBANK 0 wraps
// to the top of the chip.
#ifndef RTLSIM_SYSTEM_H
#define RTLSIM_SYSTEM_H

#include "cpu/rtl837x_cpu.h"
#include "sys/flashctl.h"
#include "sys/switch_core.h"
#include "sys/tables.h"
#include "sys/nic.h"
#include "sys/i2c.h"
#include "sys/board.h"
#include "sys/rtl8238b.h"
#include "sys/bankcheck.h"

#include <chrono>
#include <cstdio>
#include <deque>
#include <memory>
#include <string>
#include <vector>

class rtl837x_system
{
public:
	explicit rtl837x_system(std::unique_ptr<flash_controller> flash, const board &b = board_swtg024as());
	rtl837x_system(const std::vector<u8> &image, u32 flash_size, const board &b = board_swtg024as())
		: rtl837x_system(std::make_unique<flash_controller>(image, flash_size), b) {}

	void reset(bool chip_reset = false);
	// Run about `cycles` machine cycles. Returns false once halted.
	bool run(int cycles);
	bool halted() const { return m_halted; }

	rtl837x_cpu &cpu() { return m_cpu; }
	flash_controller &flash() { return *m_flash; }
	switch_core &core() { return m_core; }
	switch_tables &tables() { return m_tables; }
	cpu_nic &nic() { return m_nic; }
	i2c_controller &i2c() { return m_i2c; }
	u8 code_read(u16 addr, bool cpu = false);	// as the CPU sees it now (cpu: it is the CPU)
	u32 code_flash_addr(u16 addr, u8 psbank) const;

	// Link state of a physical port (0-9): a speed code as REG_LINKS has it
	// (0 10M, 1 100M, 2 1G, 4 10G, 5 2.5G, 6 5G), or LINK_DOWN. A change
	// pulses INT0, the firmware's link interrupt. set_link() is the cable. Its
	// speed is the best that the other end can do; that one offers the slower
	// ones as well, 10M and 100M at full and half duplex, or with HALF added
	// only at half, as a hub does. A copper port links at the best that both
	// ends offer, and what it offers is the firmware's setting (negotiate()).
	// An SFP cage's port links at one speed only, that of its SerDes's mode, and
	// the cable's other end has just the one that is given (offered()). UNSAID is
	// a cable whose other end nobody has described: it has the speed that the
	// module in the cage is made for, and for a copper port does up to 1G.
	// A copper module in a cage has a PHY of its own: the port links with that,
	// at the module's speed, whatever the cable's other end has.
	// ends_down(): at how many of the cable's ends there is no link because of
	// the port itself, whatever the cable. 2: its PHY is off, or it offers
	// nothing that the other end has, or its cage is off. 1, its own alone: the
	// same with a copper module, or its MAC forces the link down. Also 1 if the
	// other end has told what it offers (other_offers()): it knows by itself
	// that it has no link. phy_switched is told of a change.
	static constexpr int LINK_DOWN = -1, HALF = 8, UNSAID = 16 | 2;
	void set_link(unsigned phys_port, int speed);
	int link(unsigned phys_port) const;
	bool cable(unsigned phys_port) const { return m_link[phys_port] != LINK_DOWN; }		// is there one, link or not
	auto link_lost(unsigned phys_port) const { return m_link_lost[phys_port]; }	// when the port last lost one
	u16 links() const;		// the ports that have one, bit n physical port n
	u16 linked() const;		// ... or are in a trunk group with one that has
	int ends_down(unsigned phys_port) const;
	u16 deaf() const;		// the ports with 1, bit n physical port n
	std::function<void(unsigned phys_port)> phy_switched;
	// Whether a cage's module is made for the speed of its cable's other end
	bool module_fits(unsigned phys_port) const { return m_module[phys_port] & other_end(phys_port); }
	// The cable's other end, if it is another simulated switch's port (net/cable.h),
	// tells what it offers, and that holds from then on, whatever set_link() says.
	// begins: it begins to negotiate, so the link goes, and is back if the two
	// have something in common. offers() is what it hears of this end. began
	// is told whenever this end begins to, with whatever it offers, or stops.
	void other_offers(unsigned phys_port, u8 offers, bool begins);
	u8 offers(unsigned phys_port) const;
	std::function<void(unsigned phys_port)> began;

	// A frame comes in on a port with a link, past Open vSwitch: the L2 table learns its source and the
	// CPU gets it, if the chip has it so (sys/intake.h). True if the CPU's NIC took it.
	bool arrive(unsigned phys_port, const u8 *frame, size_t len);

	// What drives a GPIO input pin (0-63) from outside; pins nobody drives
	// read 1 (pulled up), so an empty SFP cage reads "no module".
	void set_gpio(unsigned pin, bool level) { if (pin < 64) m_gpio_ext = (m_gpio_ext & ~(1ull << pin)) | (u64(level) << pin); }

	// An SFP module in cage `slot` (the firmware's, 1-based): its EEPROM, 256 bytes at I2C
	// 0x50 and, if there are 512, the diagnostics at 0x51. Empty: pull it.
	// False if the board has no such cage.
	bool set_sfp(unsigned slot, const std::vector<u8> &eeprom);
	const board &board_info() const { return m_board; }
	rtl8238b *pse() { return m_pse.get(); }	// the board's PoE controller, if any

	void uart_input(const std::string &s) { if (m_rx.empty()) m_cpu.uart_rx_start(); m_rx.insert(m_rx.end(), s.begin(), s.end()); }
	bool uart_idle() const { return m_rx.empty(); }

	// A debugger's view (the control socket): xdata as the CPU reads it (the
	// flash window too) and writes it; an SFR as the CPU reads it, except the
	// bank stack (0xbb), whose top is read without popping it.
	u8 peek_xdata(u16 a) { return xdata_r(a); }
	void poke_xdata(u16 a, u8 d) { xdata_w(a, d); }
	u8 peek_sfr(u8 a);
	void poke_sfr(u8 a, u8 d) { m_cpu.space(rtl837x_cpu::SPACE_SFR).write_byte(a, d); }
	u8 bank_byte(u8 bank, u16 addr) const { return addr < 0x4000 ? m_code_ram[addr] : m_flash->byte(code_flash_addr(addr, bank)); }
	// The flash busy rule (doc: no banked code while the flash erases or
	// programs). With flash_busy_check and the flash's timing, the bank window
	// (code 0x4000-0xffff, and xdata 0x4000-0xbfff while it maps the flash)
	// reads 0x00 while the chip is busy (the 8x does), as the array can't be read, and every
	// such read is a violation: the first of each operation is reported
	// ("flash-busy", with the operation, the access, PC, PSBANK, SP and the
	// firmware time), all are counted.
	bool flash_busy_check = false;
	u64 flash_busy_violations = 0;
	// The flash chip, out of a system about to be thrown away (a power cut:
	// the next system is built around it).
	std::unique_ptr<flash_controller> take_flash() { return std::move(m_flash); }

	FILE *uart_out = stdout;
	bool trace_insn = false;
	std::unique_ptr<bank_checker> bankcheck;	// set to check banked constant reads
	bool trace_sfr = false;
	bool stop_on_halt = true;		// "sjmp ." stops the run (tests)
	// What the model does between instructions (a UART byte in, INT0 released,
	// a pending chip reset, the halt check) happens after each run of the CPU;
	// with slice set, only when that run crossed a multiple of slice cycles of
	// slice_phase + the CPU's cycles, so inputs go in at fixed firmware times
	// however the runs are cut (the control socket).
	u64 slice = 0, slice_phase = 0;
	u64 instructions = 0;			// counted only while tracing
	u64 cycles = 0;
	static constexpr u64 SECOND = 125000000 / 4;	// in machine cycles: the DW8051 takes 4 clocks for one
	u64 resets = 0;
	bool trace_reset = false;		// log each chip reset to stderr
	u64 uart_lines = 0;			// sent so far, to place a reset in the console
	// The early-reset hang, a model of what an RTL8373 was seen to do on the
	// bench: a chip reset made by the application before it had done the
	// switch init hung the chip until its power was cycled - the reset
	// happened, then the CPU never ran again, not even the loader's banner;
	// with the init done, every reset booted. rtlsim models no hang on a
	// guess: this one rests on that bench result, and goes no further. Only a
	// reset while code software loaded runs (code_loaded: on a loader image,
	// the application) hangs; a reset by the loader itself, or on an image
	// without one, boots, unconfirmed on silicon. What the init must have
	// done is unknown, and what marks it done is the firmware's: the caller
	// names the write (switch_init_reg, with every bit of switch_init_mask
	// set: --switch-init REG:MASK); none named, no hang. With
	// early_reset_hang, a reset before that write resets the chip as any
	// other, then holds the CPU: no instructions, no UART, frames in are
	// dropped, firmware time still passes; only a new system (a power cut)
	// gets out of it. It is reported once ("early-reset", with the firmware
	// time, PC and PSBANK at the reset). Off: every reset boots.
	bool early_reset_hang = false;
	u16 switch_init_reg = 0;
	u32 switch_init_mask = 0;
	bool switch_init_done() const { return m_switch_init; }
	bool held() const { return m_held; }
	// A chip reset now, as the firmware's write to 0x0024 makes one (the
	// early-reset hang included); counted in resets.
	void chip_reset();

private:
	u8 sfr_r(u8 a);
	void sfr_w(u8 a, u8 d);
	u8 xdata_r(offs_t a, bool cpu = false);
	void xdata_w(offs_t a, u8 d);
	void on_insn(offs_t pc);
	void map_code_pages();
	bool at_halt();
	void seed_chip();
	void model_links();
	void model_gpio();
	void model_los();
	void model_pse();
	void model_code_ram_load();
	void model_trunks();
	void forget(u16 ports);
	u8 busy_read(u32 flash_addr, u16 addr, bool code, bool cpu);

	rtl837x_cpu m_cpu;
	std::unique_ptr<flash_controller> m_flash;
	switch_core m_core;
	switch_tables m_tables{m_core};
	cpu_nic m_nic{m_core, m_tables};
	i2c_controller m_i2c{m_core};
	board m_board;
	std::unique_ptr<rtl8238b> m_pse;
	std::vector<u8> m_code_ram;		// the common code, 0x0000-0x3fff
	std::vector<u8> m_xdata;
	u8 m_sfr[256] = {};			// SFRs nobody models yet
	bool m_sfr_seen[256] = {};
	u8 m_map_flash = 1;			// SFR 0x97: xdata 0x4000-0xbfff reads the flash
	std::vector<u8> m_bank_ret;		// SFR 0xbb: a write pushes, a read pops
	bool m_bank_ret_overflow = false;
	bool m_halted = false;
	bool m_reset_pending = false;
	bool m_clock_set = false;		// HW_CONF written since the last reset: setup_clock() ran
	bool m_switch_init = false;		// the switch init done since power-on (early_reset_hang)
	bool m_held = false;			// an early reset hung the chip
	u64 m_seconds = 0;			// the whole ones that the tables know of
	std::deque<u8> m_rx;
	std::unique_ptr<util::disasm_interface> m_dasm;
	chip_identity const &m_id = m_board.id;
	u8 m_len[256] = {};
	int m_link[10] = {-1, -1, -1, -1, -1, -1, -1, -1, -1, -1};	// the cables
	u16 m_copper = 0;		// ports with a PHY: the board's, but for its SFP cages
	u16 m_10g = 0;			// ... those whose PHY does 10G, not 2.5G
	u16 m_cages = 0;		// ports of SFP cages
	u16 m_rj45 = 0;			// ... those with a copper module in the cage
	u8 m_module[10] = {};		// ... what the module in each is made for (OFFERS), 0 if it is empty
	u16 m_negotiating = 0;		// ... those that are on, and negotiate
	u16 m_held_phys = 0;		// ... an RTL8224's, while its reset pin is low
	u8 m_offer[10] = {};		// what each offers since it last began to, and
	u8 m_other[10] = {};		// what the cable's other end does: a bit each (OFFERS), for a cage's 0 if nobody said
	u16 m_told = 0;			// ports where that end said so itself
	u8 offered(unsigned phys_port) const;
	u8 other_end(unsigned phys_port) const;
	u8 offer(u8 phy) const;
	void negotiate(u8 phy);
	void reset_phys(u16 phys);
	void rtl8224_pin();
	void begin(unsigned phys_port) { if (began) began(phys_port); }
	void phy_status(u8 phy);
	void link_changed(unsigned phys_port, bool was);	// was: it had one before
	std::chrono::steady_clock::time_point m_link_lost[10];
	void relink(unsigned phys_port, const std::function<void()> &change);
	void model_cages();
	u32 cage_modes(u32 v);
	u32 force_mac(unsigned phys_port, u32 v);
	bool m_int0_pulse = false;
	bool m_window_off = false;		// bank window unmapped: the flash is busy
	u64 m_reported_op = ~0ull;		// the operation (its start) last reported
	u64 m_gpio_ext = ~0ull;		// instruction lengths, from the disassembler
};

#endif
