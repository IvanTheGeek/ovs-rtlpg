#!/usr/bin/env python3
"""test_topo.py - tools/rtlswitch.py --topo: what it makes of a topology, with nothing started.

    tests/topo/test_topo.py [--rtlsim build/rtlsim]

- Two switches on one board file that names a module: each gets a chip of its
  own, so the second has a copy of the file, and rtlsim finds the module
  from both.
- A cable is pulled and put in again at both of its ends, whichever one it is
  asked for by.
- Each end of a cable has a socket of its own and is given the other's, also
  with both on one switch, and rtlsim takes the option. A host's port has none.
- The cables of a switch with a name of 10 characters, the longest, have
  names of their own. One character more is refused: the names would be cut
  to the same 15.

Needs no root and no OVS. The image is an endless loop.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(HERE, "../../tools")
sys.path.insert(0, TOOLS)
import rtlswitch
from rtlswitch import Net, DEFAULT_BOARD

IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    d = tempfile.tempdir = tempfile.mkdtemp(prefix="rtlsim-topo-")		# Net()'s folders go there, too: one that is refused leaves its own
    image, board = os.path.join(d, "loop.bin"), os.path.join(d, "board.json")
    with open(image, "wb") as f:
        f.write(IMAGE)
    subprocess.run([sys.executable, os.path.join(TOOLS, "mksfp.py"), os.path.join(d, "sfp.bin")], check=True)
    b = json.load(open(DEFAULT_BOARD))
    next(p for p in b["ports"] if p.get("sfp"))["sfp"]["module"] = "sfp.bin"
    with open(board, "w") as f:
        json.dump(b, f)

    def net(*names, links=(), **more):
        """The topology's switches. Their directories go here: stop() is for those that ran."""
        n = Net(image, {"switches": {s: {"board": board} for s in names}, "links": list(links), **more}, rtlsim=a.rtlsim)
        for lab in n.labs.values():
            shutil.rmtree(lab.dir)
        return n

    n = net("a", "b")
    for name, lab in n.labs.items():
        r = subprocess.run([a.rtlsim, "--image", image, "--board", lab.board_file, "--cycles", "1000", "--quiet"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        check(r.returncode == 2, f"switch {name}: rtlsim takes its board file, module and all{': ' + r.stderr.strip() if r.stderr else ''}")
    uuids = [lab.board["uuid"] for lab in n.labs.values()]
    check(len(set(uuids)) == 2, f"their chips are two: {', '.join(uuids)}")
    shutil.rmtree(n.dir)

    n, asked = net("a", "b", "c", links=[["a.1", "b.2"], ["b.1", "c.1"]]), []
    rtlswitch.sudo = lambda *cmd, **kw: asked.append(cmd)
    n.link("a.1", False)
    n.link("b.2", True)
    ends = [(n.labs[s].ns, n.cables[f"{s}.{f}"]) for s, f in ("a1", "b2")]
    check(asked == [("ip", "netns", "exec", ns, "ip", "link", "set", dev, how) for how in ("down", "up") for ns, dev in ends],
          f"a cable pulled at one end and put in at the other: {', '.join(' '.join(cmd[-2:]) for cmd in asked)}")
    shutil.rmtree(n.dir)

    n, got, said = net("a", "b", "c", links=[["a.1", "b.2"], ["b.1", "c.1"], ["c.2", "c.3"]], hosts={"h": {"port": "a.3"}}), {}, []
    for name, lab in n.labs.items():
        front = {str(p["phys"]): p["front"] for p in lab.board["ports"]}
        for option, value in zip(lab.extra, lab.extra[1:]):
            if option == "--cable":
                port, sockets = value.split("=")
                got[f"{name}.{front[port]}"] = sockets.split(",")
        r = subprocess.run([a.rtlsim, "--image", image, "--board", lab.board_file, "--cycles", "1000", "--quiet", *lab.extra],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        said.append((r.returncode, r.stderr))
    here = {end: sockets[0] for end, sockets in got.items()}
    ends = [("a.1", "b.2"), ("b.1", "c.1"), ("c.2", "c.3")]
    check(len(set(here.values())) == 6 and {os.path.dirname(path) for path in here.values()} == {n.dir}
          and got == {end: [here[end], here[far]] for link in ends for end, far in (link, link[::-1])} and said == [(2, "")] * 3,
          f"three cables, one of them from a switch to itself: each of the six ends has a socket in the topology's folder, and the other's, and rtlsim takes them "
          f"{ {end: [os.path.basename(path) for path in sockets] for end, sockets in got.items()} } {said}")
    shutil.rmtree(n.dir)

    ten = "ten-chars-"
    n = net("a", ten, links=[["a.1", f"{ten}.1"], ["a.2", f"{ten}.2"]])
    names = [e for pair in n.made for e in pair]
    check(len(set(names)) == 4 and all(len(e) <= 15 for e in names), f"a name of 10 characters: the cables' ends are {', '.join(names)}")
    shutil.rmtree(n.dir)
    try:
        n = net("a", ten + "x", links=[["a.1", f"{ten}x.1"], ["a.2", f"{ten}x.2"]])
        shutil.rmtree(n.dir)
        said = "taken: " + ", ".join(e for pair in n.made for e in pair)
    except SystemExit as e:
        said = str(e)
    check("too long" in said, f"one of 11: {said}")
    shutil.rmtree(d)
    print("test_topo: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
