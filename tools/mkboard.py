#!/usr/bin/env python3
"""mkboard.py - draft rtlsim board files from RTLPlayground's machine sources.

    tools/mkboard.py RTLPG MACHINE [-o boards/NAME.json] [--flash 512K|2M]
    tools/mkboard.py RTLPG --all [-d boards/generated]

Reads the machine's entry in machine/machines.json (its model and its PCB),
machine/pcb/PCB.c (MACHINE_CHIPSET and the struct machine initialiser) and
machine/pcb/PCB_init.c, and writes what rtlsim needs to know about the
hardware (sys/board.h): the chip, the flash, the front ports and the SFP
cages' wiring, and the chips beside the switch chip. A tree from before
machines.json (2026-11-23) has machine/MACHINE.h (MACHINE_MODEL,
MACHINE_CHIPSET), MACHINE.c (often a symlink into machine/pcb/) and
MACHINE_init.c instead.
- Ports: log_to_phys_port maps a hardware port (the index) to its front
  panel number (the value, as the CLI and web UI print it; NOP or 0: none).
- SFP cages: sds_settings[0] is hardware port 3's and [1] port 8's, with a
  cage's detect and LOS pins and its I2C bus (I2CBUS(SDA, SCL)). Cages count
  from 1 in front panel order. Until 2026-12-01 is_sfp gave a port's cage, and
  sfp_port[cage - 1] its pins.
- 10G copper ports: those with an EPHY_RTL8261BE in sds_settings[]. Until
  2026-12-01 n_10g was how many there are, port 3 first and then 8.
- Chips: an RTL8373 board gets the RTL8224 PHYs the firmware's RTL8373 path
  drives, with the GPIO pin that resets them if EPHY_RTL8224() names one (not
  GPIO_NA: none, or not known); a board whose init code loads an RTL8238B gets it, at PSE_ADDR on
  the GPIO pins the code bit-bangs.
- Flash: the source doesn't say (61 boards put the factory MAC at 0x1FC000,
  the 512K ones included), but RTLPlayground's pages do for most: the table in
  doc/supported_devices.md, and the one on the PCB's page in doc/devices/. It
  comes from --flash, the KNOWN_FLASH table, or those pages, or is assumed 2M
  (and the file says so).
- Identity: a UUID and lot made from the machine name, so two simulated
  boards don't share a MAC.
The result is a draft: check it, and edit what the source gets wrong.
"""
import argparse, functools, glob, hashlib, json, os, re, sys

KNOWN_FLASH = {"SWGT024_V2_0_UNMANAGED": "512K", "AMPCOM_WAM902_SWTG018AS": "2M", "POE_2G040210GSM": "2M",
               "STEAMEMO_IG204_V1": "4M"}	# its page has the chip's name only, cFeon Q32A: 32 Mbit
# The bench SWTG024AS's own identity, so its MAC stays 06:0f:00:c8:54:07
KNOWN_ID = {"SWGT024_V2_0_UNMANAGED": {"revision": "0x68", "uuid": "0xc8540700", "lot": "0x0f000000"}}


def strip_comments(s):
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", s, flags=re.S)


def gpio_numbers(rtlpg):
    pins = {}
    for m in re.finditer(r"#define\s+(GPIO\w+)\s+(0x[0-9a-fA-F]+|\d+)\b", open(os.path.join(rtlpg, "rtl837x_pins.h")).read()):
        n = int(m.group(2), 0)
        pins[m.group(1)] = None if n == 0xff else n	# GPIO_NA: not wired
    return pins


def field(src, name):
    m = re.search(r"\." + re.escape(name) + r"\s*=\s*([^,\n}]+(?:\([^)]*\))?)", src)
    return m.group(1).strip() if m else None


def array(src, name):
    m = re.search(r"\." + re.escape(name) + r"\s*=\s*\{([^}]*)\}", src)
    return [0 if x.strip() == "NOP" else int(x, 0) for x in m.group(1).split(",") if x.strip()] if m else []


def members(src, name):
    """What the initialiser sets in .NAME, one ".NAME.member = value," each."""
    return dict(re.findall(re.escape("." + name) + r"\.(\w+)\s*=\s*([^,\n(]+(?:\([^)]*\))?)\s*,", src))


def name(s):
    """A device's or a PCB's name as the machines have it: capitals, figures and single underscores."""
    return re.sub(r"[^A-Z0-9]+", "_", s.upper()).strip("_")


@functools.lru_cache
def devices(rtlpg):
    """The rows of RTLPlayground's tables of devices: [({its names}, its PCB, its flash in bytes or None, the page)]."""
    rows = []
    for path in [os.path.join(rtlpg, "doc/supported_devices.md")] + sorted(glob.glob(os.path.join(rtlpg, "doc/devices/*.md"))):
        head = None
        for line in open(path, encoding="utf-8") if os.path.exists(path) else ():
            cells = [x.strip() for x in line.strip().strip("|").split("|")] if line.startswith("|") else None
            if not cells or not head:		# a table's first line names its columns
                head = cells and [x.lower() for x in cells]
            elif len(cells) == len(head) and {"brand", "type", "flash"} <= set(head):
                row = dict(zip(head, cells))
                link = re.search(r"([^/(]+)\.md\)", row.get("pcb", ""))		# the list has one; the other pages are a PCB's each
                size = re.search(r"([\d.]+) *([KM])(?:i?B)?(?![A-Za-z])", row["flash"])	# not the Mbit of "4 Mbit / 512 KB"
                rows.append(({name(row["brand"] + " " + row["type"]), name(row["type"])},		# some types have the brand in them
                             name(link[1] if link else os.path.basename(path)[:-3]),
                             int(float(size[1]) * (1 << {"K": 10, "M": 20}[size[2]])) if size else None, os.path.relpath(path, rtlpg)))
    return rows


def documented_flash(rtlpg, names, pcb):
    """(size, page) for the device of these names; (None, None) if the pages don't say. A model can come with several
    PCBs, each with a flash of its own: then only this one's row counts."""
    rows = [r for r in devices(rtlpg) if r[0] & {name(n) for n in names}]
    mine = [r for r in rows if r[1] in (name(pcb), name(pcb.split("__")[0]))]		# machine/pcb/ has PCB__VARIANT, too
    if not mine and len({r[1] for r in rows}) == 1:
        mine = rows
    found = {r[2]: r[3] for r in reversed(mine) if r[2]}
    if len(found) != 1:
        return None, None
    (size, page), = found.items()
    return f"{size >> 20}M" if size >= 1 << 20 else f"{size >> 10}K", page


def registry(rtlpg):
    """machine/machines.json as {machine: entry}; {} in a tree from before it."""
    path = os.path.join(rtlpg, "machine", "machines.json")
    return {m["machine"]: m for m in json.load(open(path))} if os.path.exists(path) else {}


def board(rtlpg, machine, flash=None):
    mdir = os.path.join(rtlpg, "machine")
    reg = registry(rtlpg)
    if reg and machine not in reg:
        raise SystemExit(f"mkboard: machine/machines.json has no {machine}")
    src = "pcb/" + reg[machine]["pcb"] if reg else machine
    h = open(os.path.join(mdir, src + (".c" if reg else ".h"))).read()
    c = strip_comments(open(os.path.join(mdir, src + ".c")).read())
    init_path = os.path.join(mdir, src + "_init.c")
    init = open(init_path).read() if os.path.exists(init_path) else ""
    pins = gpio_numbers(rtlpg)

    def pin(sym):
        if sym is None:
            return None
        if sym not in pins:
            raise SystemExit(f"mkboard: {machine}: unknown GPIO {sym}")
        return pins[sym]

    model = re.search(r'#define\s+MACHINE_MODEL\s+"([^"]*)"', h)
    chip = re.search(r"#define\s+MACHINE_CHIPSET\s+(\w+)", h)
    front, is_sfp = array(c, "log_to_phys_port"), array(c, "is_sfp")
    sfp = [members(c, f"sfp_port[{n}]") for n in (0, 1)]
    if ".sds_settings" in c:		# it doesn't number the cages
        cages = [(front[hw], hw, n) for n, hw in ((0, 3), (1, 8)) if members(c, f"sds_settings[{n}]").get("usage") == "SDS_SFP"]
        is_sfp = [0] * len(front)
        for slot, (_, hw, n) in enumerate(sorted(cages)):
            is_sfp[hw], sfp[slot] = slot + 1, members(c, f"sds_settings[{n}].sds_settings_t.sfp")
    n_10g = int(field(c, "n_10g") or 0)
    ten_g = [hw for n, hw in ((0, 3), (1, 8)) if n < n_10g or re.search(rf"\.sds_settings\[{n}\]\s*=\s*EPHY_RTL8261BE\b", c)]
    ports = []
    for hw, f in enumerate(front):
        if not f:
            continue
        p = {"phys": hw, "front": str(f)}
        slot = is_sfp[hw] if hw < len(is_sfp) else 0
        if slot:
            s = sfp[slot - 1]
            i2c = re.match(r"I2CBUS\(\s*(\w+)\s*,\s*(\w+)\s*\)", s.get("i2c", ""))
            p["sfp"] = {"slot": slot, "detect_gpio": pin(s.get("pin_detect", "GPIO_NA")),
                        "los_gpio": pin(s.get("pin_los", "GPIO_NA")),
                        "i2c": [pin(i2c.group(1)), pin(i2c.group(2))] if i2c else None, "module": None}
        elif hw in ten_g:
            p["speed"] = "10g"
        ports.append(p)
    ports.sort(key=lambda p: int(p["front"]))

    chips = []
    if chip and chip.group(1) == "RTL8373":
        named = re.search(r"=\s*EPHY_RTL8224\(\s*(\w+)\s*\)", c)
        reset = pin(named.group(1)) if named else None
        chips.append({"type": "rtl8224", "comment": "the RTL8373 path's PHYs; not modelled yet"} if reset is None else {"type": "rtl8224", "reset_gpio": reset})
    if "RTL8238" in init:
        addr = re.search(r"#define\s+PSE_ADDR\s+(0x[0-9a-fA-F]+)", init)
        sda = re.search(r"gpio_pin_test\((GPIO\d+_I2C_SDA\d)\)", init)
        scl = re.search(r"gpio_pin_test\((GPIO\d+_I2C_SCL\d)\)", init)
        chips.append({"type": "rtl8238b", "i2c": [pin(sda.group(1)) if sda else None, pin(scl.group(1)) if scl else None],
                      "addr": addr.group(1) if addr else None})

    title = reg[machine]["friendly_name"] if reg else model.group(1) if model else machine
    size, page = flash or KNOWN_FLASH.get(machine), None
    if not size:
        pcb = reg[machine]["pcb"] if reg else os.path.basename(os.path.realpath(os.path.join(mdir, src + ".c")))[:-2]
        size, page = documented_flash(rtlpg, (title, machine), pcb)
    digest = hashlib.sha256(machine.encode()).digest()
    ident = KNOWN_ID.get(machine, {"uuid": "0x%02x%02x%02x00" % (digest[0], digest[1], digest[2]),
                                   "lot": "0x%02x000000" % (digest[3] | 1)})
    b = {"name": machine.lower(),
         "comment": f"Drafted by tools/mkboard.py from RTLPlayground machine/{src}." + ("c" if reg else "{h,c}")
                    + (f" ({os.path.basename(os.path.realpath(os.path.join(mdir, src + '.c')))})"
                       if os.path.islink(os.path.join(mdir, src + ".c")) else "") + ".",
         "model": title,
         "chip": chip.group(1) if chip else "RTL8372",
         **ident,
         "flash": {"size": size or "2M", "jedec": "ef40"}}
    if not size:
        b["flash"]["comment"] = "assumed: the source doesn't say"
    elif page:
        b["flash"]["comment"] = f"from RTLPlayground's {page}"
    mac = field(c, "mac_flash_offset")
    if mac:
        b["factory_mac_at"] = mac
    reset = field(c, "reset_pin")
    if reset and pin(reset) is not None:
        b["reset_gpio"] = pin(reset)
    b["ports"] = ports
    if chips:
        b["chips"] = chips
    return b


def dump(b):
    """JSON with one port a line, as the hand-written files were."""
    head = {k: v for k, v in b.items() if k not in ("ports", "chips")}
    s = json.dumps(head, indent=2)[:-2] + ',\n  "ports": [\n'
    s += ",\n".join("    " + json.dumps(p) for p in b["ports"]) + "\n  ]"
    if "chips" in b:
        s += ',\n  "chips": [\n' + ",\n".join("    " + json.dumps(c) for c in b["chips"]) + "\n  ]"
    return s + "\n}\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("rtlpg")
    ap.add_argument("machine", nargs="?")
    ap.add_argument("-o", "--out")
    ap.add_argument("--flash")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("-d", "--dir", default="boards/generated")
    a = ap.parse_args()
    if a.all:
        os.makedirs(a.dir, exist_ok=True)
        names = sorted(registry(a.rtlpg)) or \
                sorted(f[:-2] for f in os.listdir(os.path.join(a.rtlpg, "machine"))
                       if f.endswith(".c") and not f.endswith("_init.c") and os.path.exists(os.path.join(a.rtlpg, "machine", f[:-2] + ".h")))
        if not names:
            raise SystemExit(f"mkboard: no machines in {a.rtlpg}/machine")
        for n in names:
            open(os.path.join(a.dir, n.lower() + ".json"), "w").write(dump(board(a.rtlpg, n)))
        print(f"mkboard: {len(names)} boards in {a.dir}")
        return
    if not a.machine:
        ap.error("MACHINE or --all")
    out = dump(board(a.rtlpg, a.machine, a.flash))
    if a.out:
        open(a.out, "w").write(out)
    else:
        sys.stdout.write(out)


if __name__ == "__main__":
    main()
