#!/usr/bin/env python3
"""test_ofp_restart.py - the switch's flows go with a chip reset, without OVS or a firmware.

    tests/ofp/test_ofp_restart.py [--rtlsim build/rtlsim]

The test is the switch (test_ofp.py), and the image does a step for each
character that it is sent (tests/phy/test_port_off.py): it sets the chip up as a
firmware does, and later resets it. Then rtlsim takes back all that came of it,
and what it made of a host that it had learned, and the flows are those of the
start; also if no register was set, and the host is all there is. Set up once
more, all is there again but the host.
"""
import argparse, os, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HERE, d) for d in ("..", "../phy")]
from test_ofp import P, connect
from test_port_off import code, firmware, write_image
import flows

RESET = code(flows.sfrs(0x24, 1)) + flows.LOOP		# the image starts anew before that ends
MIRROR = {0x604c: 0x100010, 0x6048: 6 << 1 | 1}		# all that port 4 does, to port 6
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    a = ap.parse_args()
    host = bytes.fromhex("020000000001")
    with tempfile.TemporaryDirectory(prefix="rtlsim-ofp-") as d:
        image, sock = os.path.join(d, "steps.bin"), os.path.join(d, "s")
        for name, regs in ("a plain switch with a mirror", {**flows.SWITCH, **MIRROR}), ("nothing set", {}):
            write_image(image, b"", code(w for r in regs.items() for w in flows.sfrs(*r)), RESET)
            with firmware(a.rtlsim, image, "--ofp", sock) as (_, step):
                sw = connect(sock)

                def now():
                    sw.sync()
                    return {f: sw.acts[f] for f in sw.flows}
                got = [now()]
                step()
                got.append(now())
                sw.frame(P, host)
                known = sw.known(host, P)
                for _ in range(2):
                    step()
                    got.append(now())
                start, up, after, again = got
                check((up != start) == bool(regs) and known and after == start and again == up,
                      f"{name}, and a host learned: {len(up)} flows and its own, {len(start)} at the start, {len(after)} after a chip reset, "
                      f"{len(again)} set up again {'' if known else 'it is not learned '}{sorted(set(after) ^ set(start))[:3] or ''}")
    print("test_ofp_restart: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
