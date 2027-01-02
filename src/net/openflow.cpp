// openflow.cpp - see openflow.h. Layouts from the OpenFlow 1.3.5 spec.
#include "net/openflow.h"
#include "net/unix_socket.h"

#include <cerrno>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

enum : u8 {
	OFPT_HELLO = 0, OFPT_ERROR = 1, OFPT_ECHO_REQUEST = 2, OFPT_ECHO_REPLY = 3, OFPT_EXPERIMENTER = 4,
	OFPT_FEATURES_REQUEST = 5, OFPT_FEATURES_REPLY = 6, OFPT_SET_CONFIG = 9,
	OFPT_PACKET_IN = 10, OFPT_FLOW_REMOVED = 11, OFPT_PORT_STATUS = 12, OFPT_PACKET_OUT = 13, OFPT_FLOW_MOD = 14,
	OFPT_PORT_MOD = 16,
	OFPT_MULTIPART_REQUEST = 18, OFPT_MULTIPART_REPLY = 19, OFPT_BARRIER_REQUEST = 20, OFPT_BARRIER_REPLY = 21,
	OFPT_METER_MOD = 29,
};
enum : u32 { OFPP_CONTROLLER = 0xfffffffd, OFPP_ANY = 0xffffffff, OFP_NO_BUFFER = 0xffffffff };
enum : u32 { OFPPC_PORT_DOWN = 1 << 0, OFPPC_NO_RECV = 1 << 2, OFPPC_NO_FWD = 1 << 5 };
enum : u16 { OFPMP_PORT_STATS = 4, OFPMP_PORT_DESC = 13, OFPCML_NO_BUFFER = 0xffff };
enum : u16 { OFPP_IN_PORT = 0xfff8 };		// as Open vSwitch's own actions have it
static constexpr u8 OFP_VERSION = 4;
static constexpr size_t OFP_PORT_LEN = 64, OFP_PORT_STATS_LEN = 112;

static void put8(std::vector<u8> &v, u8 x) { v.push_back(x); }
static void put16(std::vector<u8> &v, u16 x) { v.push_back(x >> 8); v.push_back(x); }
static void put32(std::vector<u8> &v, u32 x) { put16(v, x >> 16); put16(v, x); }
static void put64(std::vector<u8> &v, u64 x) { put32(v, x >> 32); put32(v, x); }
static void pad(std::vector<u8> &v, size_t n) { v.insert(v.end(), n, 0); }
static u16 get16(const u8 *p) { return (p[0] << 8) | p[1]; }
static u32 get32(const u8 *p) { return (u32(get16(p)) << 16) | get16(p + 2); }
static u64 get64(const u8 *p) { return (u64(get32(p)) << 32) | get32(p + 4); }

// OXM headers (OpenFlow basic class): field << 9 | hasmask << 8 | length
enum : u32 {
	OXM_IN_PORT = 0x80000004, OXM_METADATA = 0x80000408, OXM_METADATA_W = 0x80000510,
	OXM_ETH_DST = 0x80000606, OXM_ETH_DST_W = 0x8000070c, OXM_ETH_SRC = 0x80000806,
	OXM_ETH_TYPE = 0x80000a02, OXM_VLAN_VID = 0x80000c02, OXM_VLAN_VID_W = 0x80000d04,
	OXM_IP_PROTO = 0x80001401, OXM_IPV4_SRC = 0x80001604, OXM_IPV4_DST = 0x80001804, OXM_IPV4_DST_W = 0x80001908,
	OXM_UDP_DST = 0x80002002, OXM_ARP_OP = 0x80002a02,
	NXM_VLAN_TCI = 0x00000802, NXM_REG1 = 0x00010204,	// Open vSwitch's own classes: the whole tag, or 0; a register
};
enum : u8 { OFPFC_ADD = 0, OFPFC_DELETE = 3, OFPFC_DELETE_STRICT = 4 };
enum : u16 { OFPMC_ADD = 0, OFPMC_MODIFY = 1, OFPMC_DELETE = 2 };
enum : u32 { OFPM_ALL = 0xffffffff };

// A bundle of messages, which the switch takes all at once or not at all. OpenFlow
// has it from 1.4 on; for 1.3 it is an extension of the ONF's, which OVS knows.
enum : u32 { ONF_ID = 0x4f4e4600, ONFT_BUNDLE_CONTROL = 2300, ONFT_BUNDLE_ADD_MESSAGE = 2301 };
enum : u16 { OFPBCT_OPEN_REQUEST = 0, OFPBCT_COMMIT_REQUEST = 4 };
enum : u16 { OFPBF_ATOMIC = 1, OFPBF_ORDERED = 2 };
static constexpr u32 COUNTS_XID = 0xfffff000;	// a request for the ports' counts has this, and see ask_counts()
static constexpr u32 BUNDLE_XID = 0xffffffff;	// what opens and commits one has this, and so an error about it

static void put_bundle(std::vector<u8> &m, u32 kind, u16 type)
{
	put32(m, ONF_ID);
	put32(m, kind);
	put32(m, 0);			// the bundle's ID: there is one at a time
	put16(m, type);
	put16(m, OFPBF_ATOMIC | OFPBF_ORDERED);
}

static void put_header(std::vector<u8> &m, u8 type, size_t body, u32 xid)
{
	put8(m, OFP_VERSION);
	put8(m, type);
	put16(m, 8 + body);
	put32(m, xid);
}

// A flow's match, padded to 8 bytes.
static void put_match(std::vector<u8> &m, const flow &f)
{
	std::vector<u8> o;
	if (f.in_port) {
		put32(o, OXM_IN_PORT);
		put32(o, f.in_port);
	}
	if (f.meta_mask) {
		put32(o, OXM_METADATA_W);
		put64(o, f.meta);
		put64(o, f.meta_mask);
	}
	if (f.has_dst) {
		bool const exact = f.dst_mask == flow::EXACT;
		put32(o, exact ? OXM_ETH_DST : OXM_ETH_DST_W);
		o.insert(o.end(), f.dst.begin(), f.dst.end());
		if (!exact)
			o.insert(o.end(), f.dst_mask.begin(), f.dst_mask.end());
	}
	if (f.has_src) {
		put32(o, OXM_ETH_SRC);
		o.insert(o.end(), f.src.begin(), f.src.end());
	}
	if (f.eth_type >= 0) {
		put32(o, OXM_ETH_TYPE);
		put16(o, f.eth_type);
	}
	if (f.vlan_vid >= 0) {
		put32(o, f.vlan_mask == 0x1fff ? OXM_VLAN_VID : OXM_VLAN_VID_W);
		put16(o, f.vlan_vid);
		if (f.vlan_mask != 0x1fff)
			put16(o, f.vlan_mask);
	}
	if (f.ip_proto >= 0) {
		put32(o, OXM_IP_PROTO);
		o.push_back(f.ip_proto);
	}
	if (f.has_ipv4_src) {
		put32(o, OXM_IPV4_SRC);
		put32(o, f.ipv4_src);
	}
	if (f.has_ipv4_dst) {
		put32(o, f.ipv4_dst_mask == 0xffffffff ? OXM_IPV4_DST : OXM_IPV4_DST_W);
		put32(o, f.ipv4_dst);
		if (f.ipv4_dst_mask != 0xffffffff)
			put32(o, f.ipv4_dst_mask);
	}
	if (f.udp_dst >= 0) {
		put32(o, OXM_UDP_DST);
		put16(o, f.udp_dst);
	}
	if (f.arp_op >= 0) {
		put32(o, OXM_ARP_OP);
		put16(o, f.arp_op);
	}
	put16(m, 1);			// OXM
	put16(m, 4 + o.size());
	m.insert(m.end(), o.begin(), o.end());
	pad(m, (8 - (4 + o.size()) % 8) % 8);
}

// The head of an action of Open vSwitch's own
static void put_nx(std::vector<u8> &m, u16 len, u16 subtype)
{
	put16(m, 0xffff);
	put16(m, len);
	put32(m, 0x2320);			// its vendor ID (Nicira)
	put16(m, subtype);
}

// resubmit(PORT,TABLE)
static void put_resubmit(std::vector<u8> &m, u16 port, u8 table)
{
	put_nx(m, 16, 14);			// NXAST_RESUBMIT_TABLE
	put16(m, port);
	put8(m, table);
	pad(m, 3);
}

static void put_actions(std::vector<u8> &m, const std::vector<of_action> &acts)
{
	for (auto &a : acts) {
		switch (a.type) {
		case of_action::OUTPUT:
			if (a.table) {
				// clone(resubmit(PORT,TABLE),output(port=PORT,max_len=65535)). A meter that drops a
				// frame ends the whole list that it is in, but in a clone only the clone's. For Open
				// vSwitch to make a real one, an action has to be in it that can't be undone. One
				// in the table that it resubmits to doesn't count; cutting the frame off does,
				// here at more than it can have.
				put_nx(m, 48, 42);	// NXAST_CLONE
				pad(m, 6);
				put_resubmit(m, a.arg, a.table);
				put_nx(m, 16, 39);	// NXAST_OUTPUT_TRUNC
				put16(m, a.arg);
				put32(m, 65535);
				break;
			}
			[[fallthrough]];
		case of_action::CONTROLLER:
			put16(m, 0);
			put16(m, 16);
			put32(m, a.type == of_action::CONTROLLER ? OFPP_CONTROLLER : a.arg);
			put16(m, OFPCML_NO_BUFFER);
			pad(m, 6);
			break;
		case of_action::PUSH_VLAN:
			put16(m, 17);
			put16(m, 8);
			put16(m, a.arg);
			pad(m, 2);
			break;
		case of_action::POP_VLAN:
			put16(m, 18);
			put16(m, 8);
			pad(m, 4);
			break;
		case of_action::SET_VID:
			put16(m, 25);		// set-field: the OXM, padded to 8
			put16(m, 16);
			put32(m, OXM_VLAN_VID);
			put16(m, flow::VID_PRESENT | a.arg);
			pad(m, 6);
			break;
		case of_action::ONE_OF: {	// bundle(symmetric_l4,0,hrw,ofport,members:...), or bundle_load
			unsigned const n = __builtin_popcount(a.arg), list = (2 * n + 7) / 8 * 8;
			put_nx(m, 32 + list, a.table ? 13 : 12);	// NXAST_BUNDLE_LOAD, NXAST_BUNDLE
			put16(m, 1);		// NX_BD_ALG_HRW: the highest weight among the live members
			put16(m, 1);		// NX_HASH_FIELDS_SYMMETRIC_L4
			put16(m, 0);		// the hash's basis
			put32(m, 0x0002);	// the members are ports (NXM_OF_IN_PORT)
			put16(m, n);
			put16(m, a.table ? 16 << 6 | 15 : 0);	// output there, or load it into bits 31:16
			put32(m, a.table ? OXM_METADATA : 0);
			pad(m, 4);
			for (unsigned p = 0; p < 32; p++)
				if (a.arg >> p & 1)
					put16(m, p);
			pad(m, list - 2 * n);
			if (a.table)
				put_resubmit(m, OFPP_IN_PORT, a.table);
			break;
		}
		case of_action::RESUBMIT:
			put_resubmit(m, OFPP_IN_PORT, a.arg);
			break;
		case of_action::MARK:		// load:1->OXM_OF_METADATA[arg]
			put_nx(m, 24, 7);	// NXAST_REG_LOAD
			put16(m, a.arg << 6);	// one bit, that one
			put32(m, OXM_METADATA);
			put64(m, 1);
			break;
		case of_action::KEEP_TAG:	// move:NXM_OF_VLAN_TCI[]->NXM_NX_REG1[0..15]
		case of_action::KEPT_TAG:	// and back
			put_nx(m, 24, 6);	// NXAST_REG_MOVE
			put16(m, 16);		// bits, from the lowest on, there and here
			put32(m, 0);
			put32(m, a.type == of_action::KEEP_TAG ? NXM_VLAN_TCI : NXM_REG1);
			put32(m, a.type == of_action::KEEP_TAG ? NXM_REG1 : NXM_VLAN_TCI);
			break;
		}
	}
}

of_controller::of_controller(const std::string &path) : m_path(path)
{
	sockaddr_un sa = {};
	sa.sun_family = AF_UNIX;
	if (path.size() >= sizeof sa.sun_path)
		throw std::runtime_error("socket path too long: " + path);
	strcpy(sa.sun_path, path.c_str());
	unlink_socket(path);
	m_listen = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
	if (m_listen < 0 || bind(m_listen, (sockaddr *)&sa, sizeof sa) < 0 || listen(m_listen, 1) < 0)
		throw std::runtime_error("cannot listen on " + path + ": " + strerror(errno));
}

of_controller::~of_controller()
{
	for (unsigned p = 0; p < 10; p++)
		take_link(p, 0);
	drop();
	if (m_listen >= 0)
		close(m_listen);
	unlink(m_path.c_str());
}

void of_controller::drop()
{
	if (m_conn >= 0) {
		close(m_conn);
		if (trace)
			fprintf(stderr, "OF: switch disconnected\n");
	}
	m_conn = -1;
	m_in.clear();
}

void of_controller::send(u8 type, const std::vector<u8> &body, u32 xid)
{
	if (m_conn < 0)
		return;
	std::vector<u8> m;
	put_header(m, type, body.size(), xid ? xid : m_xid++);
	m.insert(m.end(), body.begin(), body.end());
	size_t done = 0;
	while (m_conn >= 0 && done < m.size()) {
		ssize_t n = ::send(m_conn, m.data() + done, m.size() - done, MSG_NOSIGNAL);
		if (n < 0 && (errno == EINTR || errno == EAGAIN)) {
			// The switch is slow to read: wait for room rather than drop. And read
			// meanwhile: OVS doesn't while 100 of its answers and notices are waiting,
			// so each would wait for the other, until OVS gives up after 10 s.
			fd_set r, w;
			FD_ZERO(&r);
			FD_SET(m_conn, &r);
			w = r;
			select(m_conn + 1, &r, &w, nullptr, nullptr);
			if (FD_ISSET(m_conn, &r))
				receive();		// the switch may be gone then
			continue;
		}
		if (n <= 0) {
			drop();
			return;
		}
		done += n;
	}
}

// Read what the switch has sent. False if there is no more, or no switch.
bool of_controller::receive()
{
	u8 buf[65536];
	ssize_t const n = read(m_conn, buf, sizeof buf);
	if (n > 0)
		m_in.insert(m_in.end(), buf, buf + n);
	else if (n == 0 || (errno != EAGAIN && errno != EINTR))
		drop();
	return n > 0;
}

// A new connection: hello, then replace the flow table with the table-miss
// flow to the controller, and ask what ports there are.
void of_controller::start()
{
	send(OFPT_HELLO, {});
	send(OFPT_FEATURES_REQUEST, {});
	std::vector<u8> cfg;
	put16(cfg, 0);
	put16(cfg, OFPCML_NO_BUFFER);
	send(OFPT_SET_CONFIG, cfg);
	ask_counts();				// before any flow of ours lets a frame through

	m_bundles = true;
	m_open = false;
	replace();

	std::vector<u8> mp;
	put16(mp, OFPMP_PORT_DESC);
	put16(mp, 0);
	pad(mp, 4);
	send(OFPT_MULTIPART_REQUEST, mp);
	send(OFPT_BARRIER_REQUEST, {});
}

// The request's number has the ports that have let nothing in since the last
// one: what came to them isn't the chip's to count, but Open vSwitch does.
void of_controller::ask_counts()
{
	u32 shut = 0;
	for (unsigned p = 0; p < 10; p++)
		shut |= u32((m_ports[p].want & OFPPC_NO_RECV) != 0) << p;
	std::vector<u8> m;
	put16(m, OFPMP_PORT_STATS);
	put16(m, 0);
	pad(m, 4);
	put32(m, OFPP_ANY);
	pad(m, 4);
	send(OFPT_MULTIPART_REQUEST, m, COUNTS_XID | shut);
	m_counts_asked = true;
}

// Whatever flows and meters the switch has, they go, and all that it should have come.
void of_controller::replace()
{
	flow all;
	all.table = 0xff;			// delete everything, in every table
	flow_mod(OFPFC_DELETE, all);
	meter_mod(OFPMC_DELETE, {OFPM_ALL});
	m_installed.clear();
	m_meters.clear();
	sync();
}

// The start or the end of a bundle, which flow_mod() fills in between.
void of_controller::bundle(u16 type)
{
	std::vector<u8> m;
	put_bundle(m, ONFT_BUNDLE_CONTROL, type);
	m_open = type == OFPBCT_OPEN_REQUEST;
	send(OFPT_EXPERIMENTER, m, BUNDLE_XID);
}

void of_controller::flow_mod(u8 command, const flow &f)
{
	std::vector<u8> m;
	put64(m, f.cookie);
	put64(m, 0);			// cookie mask: a delete takes the flow whatever its cookie
	put8(m, f.table);
	put8(m, command);
	put16(m, f.idle_timeout);
	put16(m, 0);			// hard timeout
	put16(m, f.priority);
	put32(m, OFP_NO_BUFFER);
	put32(m, OFPP_ANY);		// out port, out group: any (deletes)
	put32(m, OFPP_ANY);
	put16(m, f.send_removed ? 1 : 0);	// OFPFF_SEND_FLOW_REM
	pad(m, 2);
	put_match(m, f);
	if (command == OFPFC_ADD) {
		if (f.meter.id) {
			put16(m, 6);		// meter
			put16(m, 8);
			put32(m, f.meter.id);
		}
		if (!f.actions.empty()) {
			std::vector<u8> a;
			put_actions(a, f.actions);
			put16(m, 4);		// apply actions
			put16(m, 8 + a.size());
			pad(m, 4);
			m.insert(m.end(), a.begin(), a.end());
		}
		if (f.write_meta_mask) {
			put16(m, 2);		// write metadata
			put16(m, 24);
			pad(m, 4);
			put64(m, f.write_meta);
			put64(m, f.write_meta_mask);
		}
		if (f.goto_table >= 0) {
			put16(m, 1);		// goto table
			put16(m, 8);
			put8(m, f.goto_table);
			pad(m, 3);
		}
	}
	if (!m_bundles) {
		send(OFPT_FLOW_MOD, m);
		return;
	}
	if (!m_open)
		bundle(OFPBCT_OPEN_REQUEST);
	u32 const xid = m_xid++;
	std::vector<u8> b;
	put_bundle(b, ONFT_BUNDLE_ADD_MESSAGE, 0);
	put_header(b, OFPT_FLOW_MOD, m.size(), xid);	// a whole message, with the xid of the one it is in
	b.insert(b.end(), m.begin(), m.end());
	send(OFPT_EXPERIMENTER, b, xid);
}

void of_controller::meter_mod(u16 command, const of_meter &mt)
{
	std::vector<u8> m;
	put16(m, command);
	put16(m, (mt.frames ? 2 : 1) | 4);	// OFPMF_PKTPS or OFPMF_KBPS, and OFPMF_BURST
	put32(m, mt.id);
	if (command != OFPMC_DELETE) {
		put16(m, 1);			// a band: drop
		put16(m, 16);
		put32(m, mt.rate);
		put32(m, mt.burst);
		pad(m, 4);
	}
	send(OFPT_METER_MOD, m);
}

void of_controller::set_flows(const std::vector<flow> &flows)
{
	m_flows = flows;
	sync();
}

u32 of_controller::ask()
{
	u32 const question = m_xid;
	send(OFPT_BARRIER_REQUEST, {});
	return question;
}

// Install what differs: deletes first, so a changed match can't linger. It is one
// bundle: a flow that is gone before the new one is there loses frames, and the
// one that floods is for all ports, so a change of one port would lose others'.
// The meters come before the flows that name them, and one that no flow names
// anymore goes last, as the switch deletes the flows that name it.
void of_controller::sync()
{
	if (m_conn < 0)
		return;
	std::vector<flow> want = m_flows;
	if (want.empty()) {			// no compiler: everything to the CPU
		flow miss;
		miss.actions.push_back({of_action::CONTROLLER});
		want.push_back(miss);
	}
	std::map<std::string, const flow *> keyed;
	std::map<u32, of_meter> meters;
	for (auto &f : want) {
		keyed[f.match_text()] = &f;
		if (f.meter.id)
			meters[f.meter.id] = f.meter;
	}
	for (auto &[id, m] : meters) {
		auto it = m_meters.find(id);
		if (it == m_meters.end() || it->second.text() != m.text())
			meter_mod(it == m_meters.end() ? OFPMC_ADD : OFPMC_MODIFY, m);
	}
	for (auto it = m_installed.begin(); it != m_installed.end();) {
		if (keyed.count(it->first)) {
			++it;
			continue;
		}
		flow_mod(OFPFC_DELETE_STRICT, it->second);
		it = m_installed.erase(it);
	}
	for (auto &[k, f] : keyed) {
		auto it = m_installed.find(k);
		if (it != m_installed.end() && it->second.text() == f->text())
			continue;
		flow &g = m_installed[k] = *f;
		g.cookie = ++m_cookie;
		flow_mod(OFPFC_ADD, g);
	}
	if (m_open)
		bundle(OFPBCT_COMMIT_REQUEST);
	for (auto &[id, m] : m_meters)
		if (!meters.count(id))
			meter_mod(OFPMC_DELETE, m);
	m_meters = std::move(meters);
	send(OFPT_BARRIER_REQUEST, {});
}

void of_controller::poll()
{
	if (m_conn < 0) {
		m_conn = accept4(m_listen, nullptr, nullptr, SOCK_NONBLOCK | SOCK_CLOEXEC);
		if (m_conn < 0)
			return;
		if (trace)
			fprintf(stderr, "OF: switch connected\n");
		start();
	}
	while (receive())
		;
	if (m_conn < 0)
		return;
	std::vector<u8> const in = std::move(m_in);
	m_in.clear();				// for what send() reads while these are handled
	size_t at = 0;
	while (in.size() - at >= 8) {
		u16 const len = get16(&in[at + 2]);
		if (len < 8) {
			fprintf(stderr, "rtlsim: OpenFlow message of length %u, dropping the switch\n", len);
			drop();
			return;
		}
		if (in.size() - at < len)
			break;
		handle(in[at + 1], get32(&in[at + 4]), &in[at + 8], len - 8);
		if (m_conn < 0)
			return;
		at += len;
	}
	m_in.insert(m_in.begin(), in.begin() + at, in.end());
	if (!m_counts_asked && std::chrono::steady_clock::now() >= m_counts_next)
		ask_counts();
}

void of_controller::port(const u8 *p, bool deleted)
{
	u32 const no = get32(p);
	if (no < 1 || no > 10)
		return;
	bool const up = !(get32(p + 32) & 1) && !(get32(p + 36) & 1);	// not PORT_DOWN, not LINK_DOWN
	if (trace)
		fprintf(stderr, "OF: port %u (%.16s) %s\n", no, (const char *)p + 16, deleted ? "gone" : up ? "up" : "down");
	port_info &i = m_ports[no - 1];
	i.there = !deleted;
	i.config = get32(p + 32);
	std::copy(p + 8, p + 14, i.mac);
	if (deleted)
		i.ours = 0;
	if (port_status)
		port_status(no - 1, !deleted, up && !deleted);
	port_mod(no - 1);
}

void of_controller::take_link(unsigned p, int ends)
{
	if (p < 10) {
		u32 const want = ends == 2 ? OFPPC_PORT_DOWN : ends == 1 ? OFPPC_NO_RECV | OFPPC_NO_FWD : 0;
		if ((m_ports[p].want ^ want) & OFPPC_NO_RECV)
			ask_counts();		// for what came until now
		m_ports[p].want = want;
		port_mod(p);
	}
}

// Takes a port that should be off down, or up again what this took down. The
// switch answers with a PORT_STATUS.
void of_controller::port_mod(unsigned p)
{
	port_info &i = m_ports[p];
	u32 const set = i.want & ~i.config, clear = i.ours & ~i.want;
	if (m_conn < 0 || !i.there || !(set | clear))
		return;
	i.ours = (i.ours | set) & ~clear;
	i.config = (i.config | set) & ~clear;
	std::vector<u8> m;
	put32(m, p + 1);
	pad(m, 4);
	m.insert(m.end(), i.mac, i.mac + 6);
	pad(m, 2);
	put32(m, set);			// config
	put32(m, set | clear);		// ... the bits to change
	put32(m, 0);			// advertise: as it is
	pad(m, 4);
	send(OFPT_PORT_MOD, m);
}

void of_controller::handle(u8 type, u32 xid, const u8 *b, size_t len)
{
	switch (type) {
	case OFPT_HELLO:
	case OFPT_ECHO_REPLY:
	case OFPT_EXPERIMENTER:			// that a bundle is open, or has been taken
		break;
	case OFPT_BARRIER_REPLY:
		m_answered = xid;
		break;
	case OFPT_ECHO_REQUEST:
		send(OFPT_ECHO_REPLY, std::vector<u8>(b, b + len), xid);
		break;
	case OFPT_FEATURES_REPLY:
		if (trace && len >= 8)
			fprintf(stderr, "OF: datapath %08x%08x\n", get32(b), get32(b + 4));
		break;
	case OFPT_ERROR:
		fprintf(stderr, "rtlsim: OpenFlow error type %u code %u\n", len >= 4 ? get16(b) : 0, len >= 4 ? get16(b + 2) : 0);
		if (xid == BUNDLE_XID && m_bundles) {
			// The switch took nothing of a bundle, because of one flow in it, or only its end, as the rest
			// was more than 10 s late. So all flows anew, each by itself: one that it refuses has no other
			// go with it then.
			fprintf(stderr, "rtlsim: the switch refused a change of its flows, so it gets them one by one now\n");
			m_bundles = false;
			replace();
		}
		break;
	case OFPT_MULTIPART_REPLY:
		if (len >= 8 && get16(b) == OFPMP_PORT_DESC)
			for (size_t o = 8; o + OFP_PORT_LEN <= len; o += OFP_PORT_LEN)
				port(b + o, false);
		if (len >= 8 && get16(b) == OFPMP_PORT_STATS) {
			// a port, then packets in and out, and bytes in and out
			for (size_t o = 8; o + OFP_PORT_STATS_LEN <= len; o += OFP_PORT_STATS_LEN)
				if (u32 const no = get32(b + o); no >= 1 && no <= 10 && port_counts)
					port_counts(no - 1, {{get64(b + o + 8), get64(b + o + 16)}, {get64(b + o + 24), get64(b + o + 32)}}, xid >> (no - 1) & 1);
			if (!(get16(b + 2) & 1)) {		// the last part of the reply
				m_counts_asked = false;
				m_counts_next = std::chrono::steady_clock::now() + std::chrono::milliseconds(250);
			}
		}
		break;
	case OFPT_PORT_STATUS:
		if (len >= 8 + OFP_PORT_LEN)
			port(b + 8, b[0] == 1);
		break;
	case OFPT_PACKET_IN: {
		// buffer id, total length, reason, table, cookie; the match; 2 bytes pad
		if (len < 24)
			break;
		u16 const mlen = get16(b + 18);
		size_t const data = 16 + (mlen + 7) / 8 * 8 + 2;
		u32 in_port = 0;
		for (size_t o = 16 + 4; o + 4 <= 16u + mlen && o + 4 <= len; o += 4 + b[o + 3])
			if (get32(b + o) == 0x80000004 && o + 8 <= len)	// OXM_OF_IN_PORT
				in_port = get32(b + o + 4);
		if (data <= len && in_port >= 1 && in_port <= 10 && packet_in)
			packet_in(in_port - 1, b[7], b + data, len - data);
		break;
	}
	case OFPT_FLOW_REMOVED: {
		// cookie, priority, reason, table, durations, timeouts, counts; the match
		if (len < 44)
			break;
		flow f;
		f.priority = get16(b + 8);
		f.table = b[11];
		u16 const mlen = get16(b + 42);
		for (size_t o = 44; o + 4 <= 40u + mlen && o + 4 <= len; o += 4 + b[o + 3]) {
			u32 const h = get32(b + o);
			const u8 *v = b + o + 4;
			if (o + 4 + b[o + 3] > len)
				break;
			if (h == OXM_IN_PORT)
				f.in_port = get32(v);
			else if (h == OXM_ETH_SRC) {
				f.has_src = true;
				std::copy(v, v + 6, f.src.begin());
			} else if (h == OXM_ETH_DST) {
				f.has_dst = true;
				std::copy(v, v + 6, f.dst.begin());
			} else if (h == OXM_VLAN_VID)
				f.vlan_vid = get16(v);
			else if (h == OXM_VLAN_VID_W) {
				f.vlan_vid = get16(v);
				f.vlan_mask = get16(v + 2);
			} else if (h == OXM_METADATA_W) {
				f.meta = (u64(get32(v)) << 32) | get32(v + 4);
				f.meta_mask = (u64(get32(v + 8)) << 32) | get32(v + 12);
			}
		}
		// OVS sends this late, and also for this controller's own deletes: the same flow can be
		// installed again by then, as start() does with all of them. The cookie tells which one went.
		auto it = m_installed.find(f.match_text());
		if (it == m_installed.end() || it->second.cookie != (u64(get32(b)) << 32 | get32(b + 4)))
			break;
		m_installed.erase(it);
		if (trace)
			fprintf(stderr, "OF: flow removed: %s\n", f.match_text().c_str());
		if (flow_removed)
			flow_removed(f);
		break;
	}
	default:
		if (trace)
			fprintf(stderr, "OF: message type %u ignored\n", type);
	}
}

void of_controller::packet_out(unsigned phys_port, const std::vector<u8> &frame)
{
	std::vector<u8> m;
	put32(m, OFP_NO_BUFFER);
	put32(m, OFPP_CONTROLLER);
	put16(m, 16);			// actions length
	pad(m, 6);
	put16(m, 0);			// output
	put16(m, 16);
	put32(m, phys_port + 1);
	put16(m, 0);
	pad(m, 6);
	m.insert(m.end(), frame.begin(), frame.end());
	send(OFPT_PACKET_OUT, m);
}
