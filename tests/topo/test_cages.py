#!/usr/bin/env python3
"""test_cages.py - tools/rtlswitch.py: what is plugged into an SFP cage comes with a module, with nothing started.

    tests/topo/test_cages.py [--rtlsim build/rtlsim]

- A cable between two cages has a module at each end, a host in a cage has one:
  for 1G, or for the speed that --link has for that port.
- An empty cage gets none, nor does a copper port. One that the board file has
  stays, and so does one by --sfp: rtlsim takes a cage's last.
- rtlsim takes them, and says of no cage that it is empty, or that its module is
  made for another speed than its cable.

Needs no root and no OVS. The image is an endless loop.
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(HERE, "../../tools")
sys.path.insert(0, TOOLS)
import mksfp
from rtlswitch import Lab, Net, DEFAULT_BOARD

IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop
SPEEDS = {0x67: "10g", 0x1f: "2g5", 0x0d: "1g", 0x01: "100m"}		# by the EEPROM's rate
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    d = tempfile.tempdir = tempfile.mkdtemp(prefix="rtlsim-cages-")		# the switches' folders go there, too
    image, own, board = (os.path.join(d, f) for f in ("loop.bin", "own.bin", "board.json"))
    with open(image, "wb") as f:
        f.write(IMAGE)
    with open(own, "wb") as f:
        f.write(mksfp.eeprom("10g", vendor="OWN"))
    b = json.load(open(DEFAULT_BOARD))
    next(p for p in b["ports"] if p["front"] == "5")["sfp"]["module"] = "own.bin"
    with open(board, "w") as f:
        json.dump(b, f)

    def modules(lab):
        """{cage: its module's vendor and speed}, of the last --sfp for each"""
        got = {}
        for option, value in zip(lab.extra, lab.extra[1:]):
            if option == "--sfp":
                slot, path = value.split("=", 1)
                with open(path, "rb") as f:
                    e = f.read()
                got[int(slot)] = e[20:36].decode().strip(), SPEEDS[e[12]]
        return got

    def takes(lab):
        """What rtlsim says to the switch's options, with a cable in every port that has something plugged in. Nothing is good"""
        cables = [x for p in lab.board["ports"] if p["front"] in {**lab.hosts, **lab.ports} for x in ("--link", f"{p['phys']}=up")]
        r = subprocess.run([a.rtlsim, "--image", image, "--board", lab.board_file, "--cycles", "1000", "--quiet", *cables, *lab.extra],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        return r.stderr.strip() if r.returncode == 2 else f"exit code {r.returncode}: {r.stderr.strip()}"

    net = Net(image, {"switches": {"a": {}, "b": {}}, "links": [["a.5", "b.6"], ["a.1", "b.1"]], "hosts": {"h": {"port": "b.2"}}}, rtlsim=a.rtlsim)
    got = {name: (modules(lab), takes(lab)) for name, lab in net.labs.items()}
    check(got == {"a": ({1: ("RTLSIM", "1g")}, ""), "b": ({2: ("RTLSIM", "1g")}, "")},
          f"a cable from cage 1 of a to cage 2 of b, and copper: a module at each end, in no other cage {got}")
    shutil.rmtree(net.dir)

    ip = "192.168.10.5/24"
    for what, lab, want in (("a host in cage 1", dict(hosts={"5": ip}), {1: ("RTLSIM", "1g")}),
                            ("hosts in both, --link has 10G for cage 1", dict(hosts={"5": ip, "6": None}, extra=["--link", "8=10g"]),
                             {1: ("RTLSIM", "10g"), 2: ("RTLSIM", "1g")}),
                            ("... 2.5G and 100M", dict(hosts={"5": ip, "6": None}, extra=["--link", "8=2g5", "--link", "3=100m"]),
                             {1: ("RTLSIM", "2g5"), 2: ("RTLSIM", "100m")}),
                            ("... 10G at first and then 1G for cage 1, and just a cable in 2",
                             dict(hosts={"5": ip, "6": None}, extra=["--link", "8=10g", "--link", "3=up", "--link", "8=1g"]),
                             {1: ("RTLSIM", "1g"), 2: ("RTLSIM", "1g")}),
                            ("... 10G for cage 1, whose cable has sockets, too", dict(hosts={"5": ip}, extra=["--link", "8=10g", "--cable", f"8={d}/a,{d}/b"]),
                             {1: ("RTLSIM", "10g")}),
                            ("an interface in cage 2", dict(ports={"6": "eth9"}), {2: ("RTLSIM", "1g")}),
                            ("a host on copper alone", dict(hosts={"1": ip}), {}),
                            ("one in cage 1, for which the board has a module", dict(hosts={"5": ip}, board=board), {}),
                            ("one in cage 1, for which --sfp has a module", dict(hosts={"5": ip}, extra=["--sfp", f"1={own}"]), {1: ("OWN", "10g")})):
        lab = Lab(image, rtlsim=a.rtlsim, **lab)
        got = modules(lab), takes(lab)
        check(got == (want, ""), f"{what}: {got}")
    shutil.rmtree(d)
    print("test_cages: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
