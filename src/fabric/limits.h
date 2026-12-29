// limits.h - what the chip limits on a port, as Open vSwitch's meters: what it
// takes in, what it sends out, and what of it floods (storm control).
//
// A port takes in and sends out no more than a rate, if one is set
// (IGBW_PORT_CTRL 0x4c18 + 4 * port, EGBW_PORT_CTRL 0x1c34 + 0x400 * port: on
// in bit 20, and steps of 16 kbit/s). Some kinds of frames come in whatever the
// rate, as IGBW_CTRL (0x4c10) says, and the CPU's own go out, if EGBW_CTRL
// (0x447c) says so, as RTLPlayground has it. Here they always do.
//
// Storm control takes four kinds of frames that come in on a port, each with a
// switch of its own (STORM_CTRL 0x54e4 + 4 * kind, a bit a port): broadcasts,
// multicast to a group in the address table, unicast to an address that isn't,
// and multicast to a group that isn't. Each gets one of the chip's 64 meters
// (STORM_MIDX), which has a rate in kbit/s or in frames a second, and a burst;
// ports and kinds that are given the same one share it.
//
// From RTLPlayground's doc/bandwidth.md and doc/storm_control.md, and from the
// measurements in its pull request 455:
// - a frame counts with its check sequence, and, as RTLPlayground sets the chip,
//   without preamble and gap;
// - a meter fills up at its rate, to its burst, and what finds it empty is
//   dropped: at 100 frames a second and a burst of 512, 1,019 got through in 5
//   s. The burst is in frames then; in bytes with a rate in kbit/s, as 84
//   frames of 109 bytes got through in 5 s at 1 kbit/s and a burst of 8,192.
//
// A port's own limit has no burst that a firmware sets. Measured on an RTL8372,
// with frames at 2.5 Gbit/s and limits of 1, 10 and 100 Mbit/s:
// - a port that drops what is over its rate lets 64 KB in at once, whatever the
//   rate: 66 frames of 1,000 bytes, or 632 of 100. Then it takes in nothing
//   until 32 KB have come back, 35 frames of 1,000 bytes at a time. The source of
//   a frame that it drops isn't learned;
// - with flow control on (IGBW_PORT_FC_CTRL, 0x4c8c, a bit a port), it has the
//   sender wait at these points, by PAUSE frames, and nothing is lost;
// - what a port is to send out over its rate waits, after 32 KB at once. But a
//   mirror port's copies hold nobody up: of 1,100 frames of 1,000 bytes that
//   came in 8 ms, with a limit of 10 Mbit/s, 70 were sent, the last of them 29 ms
//   after the first. So some 28 can wait. Here 64 KB get through at once.
//
// Registers that no firmware writes hold these amounts, and read the same there
// for every port: where the way in shuts (0x4c3c + 8 * port, 64 KB) and opens
// again (0x4c40 + 8 * port, 32 KB), and how much goes out at once (0x1c38 +
// 0x400 * port, 32 KB). They aren't followed here.
//
// Other than on the chip:
// - Open vSwitch doesn't count the check sequence, so up to 7 % more gets
//   through when the frames are short;
// - nothing can wait here: it is dropped. So with flow control, and on the way
//   out, a limit lets a quarter of a second at the rate through at once, 64 KB
//   at least. TCP then gets 96 % of a limit of 4 Mbit/s, as doc/bandwidth.md
//   measured on a switch; with 64 KB there, it got 59 %;
// - a port that drops takes a frame in as soon as there is room for that one;
// - the chip looks at a port's own limit and a storm's side by side, so with
//   both, less than either gets through. Here the lower one decides, as on the
//   chip with flow control;
// - Open vSwitch fills a meter only once a millisecond, and late on a busy
//   machine. So a storm's burst is 10 ms at the rate or more, whatever the
//   chip's meter has, and a port that drops lets 5 ms at the rate in at once,
//   where that is more than 64 KB: over 100 Mbit/s.
// Not known: whether the chip learns the source of a frame that is over a
// storm's limit. Here it does.
#ifndef RTLSIM_LIMITS_H
#define RTLSIM_LIMITS_H

#include "fabric/flow.h"
#include "sys/switch_core.h"

#include <vector>

enum storm : u8 { STORM_BROADCAST = 0, STORM_GROUP = 1, STORM_UNICAST = 2, STORM_MULTICAST = 3 };

// The limit's meter, its id 0 without one.
of_meter limit_in(const switch_core &core, unsigned port);
of_meter limit_out(const switch_core &core, unsigned port);
of_meter limit_copies(const switch_core &core, unsigned port);	// a mirror port's copies pass this one first
of_meter limit_storm(const switch_core &core, unsigned port, storm kind);

// The tables of the limits (fabric/compiler.h), for these ports.
void compile_limits(const switch_core &core, const std::vector<unsigned> &ports, std::vector<flow> &fl);

#endif
