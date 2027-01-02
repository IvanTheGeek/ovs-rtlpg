#!/usr/bin/env python3
"""test_socket_path.py - a path that rtlsim is to listen at, and what is there already.

    tests/ctl/test_socket_path.py [--rtlsim build/rtlsim]

For --control, --nic, --ofp and --cable, each:
- a file of another kind at that path stays as it is, and rtlsim says that the
  path is taken and doesn't start;
- the socket that an earlier run left there, one that was killed, makes room.

The image is an endless loop: no firmware.
"""
import argparse, os, socket, subprocess, sys, tempfile, time
HERE = os.path.dirname(os.path.abspath(__file__))

IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop
OPTIONS = {"--control": ["{}"], "--nic": ["{}", "--nic-port", "4"], "--ofp": ["{}"], "--cable": ["4={},{}-far"]}
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-path-") as d:
        image = os.path.join(d, "loop.bin")
        with open(image, "wb") as f:
            f.write(IMAGE)

        def begin(option, where):
            """Whether rtlsim listens there, or else its exit code, and what it says"""
            p, listens = subprocess.Popen([a.rtlsim, option, *(x.format(where, where) for x in OPTIONS[option]), "--image", image, "--quiet"],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True), False
            while not listens and p.poll() is None:
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM if option == "--cable" else socket.SOCK_STREAM) as s:
                        s.connect(where)
                        listens = True
                except OSError:
                    time.sleep(0.01)
            p.kill()
            said = p.communicate()[1]
            return listens or p.returncode, said

        for option in OPTIONS:
            for name, what in ("file", "a file"), ("link", "a link to one"), ("folder", "a folder"):
                with tempfile.TemporaryDirectory(dir=d) as there:
                    path, link, folder = (os.path.join(there, n) for n in ("file", "link", "folder"))
                    with open(path, "wb") as f:
                        f.write(b"precious")
                    os.symlink(path, link)
                    os.mkdir(folder)
                    where = os.path.join(there, name)
                    got = begin(option, where)
                    kept = os.path.isfile(path) and os.path.getsize(path) == 8 and os.path.islink(link) and os.path.isdir(folder)
                check(kept and got == (1, f"rtlsim: cannot listen on {where}: Address already in use\n"), f"{option} with {what} there: it stays, and rtlsim says so {got}")
            with tempfile.TemporaryDirectory(dir=d) as there:
                where = os.path.join(there, "sock")
                with socket.socket(socket.AF_UNIX) as s:
                    s.bind(where)			# closed, and its name stays, as when rtlsim is killed
                got = begin(option, where)
            check(got == (True, ""), f"{option} with a socket there that nobody listens at: rtlsim does {got}")
    print("test_socket_path: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
