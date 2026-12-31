#!/usr/bin/env python3
"""test_other_ovs.py - tools/privovs.py: which Open vSwitch it starts.

    tests/topo/test_other_ovs.py

- With OVS_PREFIX, every program and the database's schema are from the folder
  that it names. Its programs are stand-ins here that write down who was called,
  and sudo is one that leaves out the network namespace.
- Without it, they are the system's, by the same names as ever.

Needs no root and no OVS.
"""
import json, os, shutil, stat, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(HERE, "../../tools")

failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def program(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("#!/bin/sh\n" + text)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)


# what a test does with it: start, a bridge with its controller, a look at its flows
USE = """import sys; sys.path.insert(0, sys.argv[1])
import privovs
o = privovs.Ovs("ns", sys.argv[2]); o.start(); o.bridge("sw0", controller="/none.sock"); o.ofctl("dump-flows", "sw0")"""

# the same without starting anything: the commands as they would be run
NAMES = """import json, sys; sys.path.insert(0, sys.argv[1])
import privovs, subprocess
said = []
class R: stdout, stderr, returncode = "", "", 0
privovs.subprocess.run = lambda cmd, **kw: said.append(cmd) or R
o = privovs.Ovs("ns", sys.argv[2]); o.start(); o.bridge("sw0", controller="/none.sock"); o.ofctl("dump-flows", "sw0")
print(json.dumps(said))"""


def main():
    d = tempfile.mkdtemp(prefix="rtlsim-ovs-")
    prefix, log = f"{d}/other", f"{d}/log"
    for f in ("bin/ovsdb-tool", "bin/ovs-vsctl", "bin/ovs-ofctl", "sbin/ovsdb-server", "sbin/ovs-vswitchd"):
        program(f"{prefix}/{f}", f'echo "$0 $OVS_PKGDATADIR $*" >> {log}\n')
    program(f"{prefix}/bin/ip", "")		# what it does to the namespace's interfaces needs root
    # sudo -n ip netns exec NAMESPACE COMMAND..., and sudo -n COMMAND...
    program(f"{d}/bin/sudo", 'shift; [ "$1 $2 $3" != "ip netns exec" ] || shift 4\ncase $1 in env) exec "$@" ;; esac\n')
    env = dict(os.environ, PATH=f"{d}/bin:{os.environ['PATH']}")
    env.pop("OVS_PREFIX", None)
    r = subprocess.run([sys.executable, "-c", USE, TOOLS, d], env=dict(env, OVS_PREFIX=prefix), capture_output=True, text=True)
    calls = open(log).read().splitlines() if os.path.exists(log) else []
    ran = {c.split()[0].removeprefix(prefix + "/") for c in calls}
    check(not r.returncode and ran == {"bin/ovsdb-tool", "bin/ovs-vsctl", "bin/ovs-ofctl", "sbin/ovsdb-server", "sbin/ovs-vswitchd"},
          f"OVS_PREFIX: every program is the one in that folder ({', '.join(sorted(ran))}{'; ' + r.stderr.strip()[-200:] if r.returncode else ''})")
    tool = [c for c in calls if c.startswith(f"{prefix}/bin/ovsdb-tool")]
    data = {c.split()[1] for c in calls if c not in tool}
    check(len(tool) == 1 and tool[0].endswith(f"{prefix}/share/openvswitch/vswitch.ovsschema") and data == {f"{prefix}/share/openvswitch"},
          f"... and so are the database's schema and the folder of its data ({', '.join(data)})")

    r = subprocess.run([sys.executable, "-c", NAMES, TOOLS, d], env=env, capture_output=True, text=True)
    said = json.loads(r.stdout or "[]")
    names = [w for cmd in said for w in cmd if w.rsplit("/", 1)[-1].startswith("ovs") and "." not in w and "=" not in w]
    check(names[:1] == ["ovsdb-tool"] and {"/usr/sbin/ovsdb-server", "/usr/sbin/ovs-vswitchd", "ovs-vsctl", "ovs-ofctl"} <= set(names)
          and not [w for cmd in said for w in cmd if w.startswith("PATH=")] and "/usr/share/openvswitch/vswitch.ovsschema" in said[[c[0] for c in said].index("ovsdb-tool")],
          f"without it, they are the system's ({', '.join(sorted(set(names)))}{r.stderr.strip()[-200:]})")
    shutil.rmtree(d)
    print("test_other_ovs: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
