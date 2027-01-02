// unix_socket.h - the name that rtlsim listens at.
#ifndef RTLSIM_UNIX_SOCKET_H
#define RTLSIM_UNIX_SOCKET_H

#include <string>
#include <sys/stat.h>
#include <unistd.h>

// The socket that an earlier run left at the path makes room. Any other file
// stays, and bind() says that the name is taken
inline void unlink_socket(const std::string &path)
{
	struct stat st;
	if (!lstat(path.c_str(), &st) && S_ISSOCK(st.st_mode))
		unlink(path.c_str());
}

#endif
