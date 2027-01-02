// cable.cpp - see cable.h.
#include "net/cable.h"
#include "net/unix_socket.h"

#include <cerrno>
#include <cstdio>
#include <cstring>
#include <stdexcept>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

enum : u8 { BEGINS = 1, ANSWER = 2 };

static sockaddr_un address(const std::string &path)
{
	sockaddr_un sa = {};
	sa.sun_family = AF_UNIX;
	if (path.size() >= sizeof sa.sun_path)
		throw std::runtime_error("socket path too long: " + path);
	strcpy(sa.sun_path, path.c_str());
	return sa;
}

cable_end::cable_end(const std::string &here, const std::string &there) : m_here(here), m_there(there)
{
	sockaddr_un const sa = address(here);
	address(there);
	unlink_socket(here);
	m_socket = socket(AF_UNIX, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
	if (m_socket < 0 || bind(m_socket, (const sockaddr *)&sa, sizeof sa) < 0)
		throw std::runtime_error("cannot listen on " + here + ": " + strerror(errno));
}

cable_end::~cable_end()
{
	close(m_socket);
	unlink(m_here.c_str());
}

void cable_end::poll(const std::function<u8()> &offers, const std::function<void(u8, bool)> &heard)
{
	u8 m[3];
	ssize_t n;
	while ((n = recv(m_socket, m, sizeof m, 0)) >= 0) {
		if (n != 2 || (m[0] != BEGINS && m[0] != ANSWER))
			continue;
		heard(m[1], m[0] == BEGINS);
		m_answer |= m[0] == BEGINS;
	}
	if (!m_begins && !m_answer)
		return;
	u8 const say[2] = {m_begins ? BEGINS : ANSWER, offers()};
	sockaddr_un const sa = address(m_there);
	if (sendto(m_socket, say, sizeof say, MSG_NOSIGNAL, (const sockaddr *)&sa, sizeof sa) < 0) {
		if (errno == EAGAIN)
			return;		// the other end is behind with reading: next time, with what it is then
		if (errno != ENOENT && errno != ECONNREFUSED)		// it isn't there, or not any more
			fprintf(stderr, "rtlsim: cannot send to %s: %s\n", m_there.c_str(), strerror(errno));
	}
	m_begins = m_answer = false;
}
