#!/usr/bin/env python3
"""test_mkboard.py - tools/mkboard.py on each form RTLPlayground's machine sources have had.

    tests/boards/test_mkboard.py [--rtlsim build/rtlsim] [--rtlpg RTLPLAYGROUND]

One board, the POE_2G040210GSM (two SFP cages and an RTL8238B), written in
each form:

- before 2026-11-23: machine/MACHINE.h, MACHINE.c and MACHINE_init.c;
- after it: an entry in machine/machines.json, and machine/pcb/PCB.c and
  PCB_init.c;
- since 2026-12-01: the same files, with the cages in sds_settings[].

mkboard.py --all drafts the same board from each, and rtlsim takes it. The same
for a board with two copper ports in the cages' place, one of them 10G, which
was in .n_10g until 2026-11-28 and is an EPHY_RTL8261BE in sds_settings[] since.
A tree without machines is an error. With --rtlpg (make test's RTLPG, if it is
there) it drafts every machine of that tree too.

An RTL8373's RTL8224 has the pin that resets it, if EPHY_RTL8224() names one
(SECOND_CHIP).

The flash size comes from RTLPlayground's pages, by the device's name, and by
the PCB for a model that has come with more than one: a tree for each way the
pages say it, or don't (FLASH). The tool's own table goes before them, as it
has this board, and --flash before both.
"""
import argparse, glob, json, os, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))

IMAGE = b"\x00\x40" + b"\x00\x80\xfd"		# the header; nop, sjmp to the nop
MACHINE, MODEL, PCB = "POE_2G040210GSM", "MokerLink POE-2G040210GSM", "2M_PCB49_V1_1"
PINS = "".join(f"#define {name} {n}\n" for name, n in (
    ("GPIO37", 37), ("GPIO38", 38), ("GPIO39_I2C_SDA4", 39), ("GPIO40_I2C_SCL3_MDC1", 40), ("GPIO41_I2C_SDA3_MDIO1", 41),
    ("GPIO46_I2C_SCL0", 46), ("GPIO47_I2C_SDA0", 47), ("GPIO48_I2C_SCL1", 48), ("GPIO_NA", "0xff")))
CHIPSET = "#define MACHINE_CHIPSET RTL8372\n"
STRUCT = """
__code const struct machine machine = {
	MACHINE_COMMON_SETTING,
	.mac_flash_offset = 0x1FC000,
	// Front ports 1-4 copper, 5 the left cage, 6 the right one
	%s
	.reset_pin = GPIO48_I2C_SCL1,
};
"""
IS_SFP = STRUCT % """.log_to_phys_port = {0, 0, 0, 6, 1, 2, 3, 4, 5},
	.is_sfp = {0, 0, 0, 2, 0, 0, 0, 0, 1},
	.sfp_port[0].pin_detect = GPIO38,
	.sfp_port[0].pin_los = GPIO_NA,
	.sfp_port[0].i2c = I2CBUS( GPIO39_I2C_SDA4, GPIO40_I2C_SCL3_MDC1 ),
	.sfp_port[1].pin_detect = GPIO37,
	.sfp_port[1].pin_los = GPIO_NA,
	.sfp_port[1].i2c = I2CBUS( GPIO41_I2C_SDA3_MDIO1, GPIO40_I2C_SCL3_MDC1 ),"""
SDS_SETTINGS = STRUCT % """.log_to_phys_port = {NOP, NOP, NOP, 6, 1, 2, 3, 4, 5},
	.sds_settings[0].usage = SDS_SFP,
	.sds_settings[0].sds_settings_t.sfp.pin_detect = GPIO37,
	.sds_settings[0].sds_settings_t.sfp.pin_los = GPIO_NA,
	.sds_settings[0].sds_settings_t.sfp.i2c = I2CBUS( GPIO41_I2C_SDA3_MDIO1, GPIO40_I2C_SCL3_MDC1 ),
	.sds_settings[1].usage = SDS_SFP,
	.sds_settings[1].sds_settings_t.sfp.pin_detect = GPIO38,
	.sds_settings[1].sds_settings_t.sfp.pin_los = GPIO_NA,
	.sds_settings[1].sds_settings_t.sfp.i2c = I2CBUS( GPIO39_I2C_SDA4, GPIO40_I2C_SCL3_MDC1 ),"""
INIT = """// Loads the RTL8238B's image
#define PSE_ADDR	0x20
	while (!gpio_pin_test(GPIO46_I2C_SCL0) && --t)
	ack = !gpio_pin_test(GPIO47_I2C_SDA0);
"""
REGISTRY = json.dumps([{"machine": MACHINE, "friendly_name": MODEL, "pcb": PCB}])
FORMS = {
    "machine/MACHINE.h and .c": {f"{MACHINE}.h": f'#define MACHINE_MODEL "{MODEL}"\n{CHIPSET}', f"{MACHINE}.c": IS_SFP,
                                 f"{MACHINE}_init.c": INIT},
    "machines.json, is_sfp": {"machines.json": REGISTRY, f"pcb/{PCB}.c": CHIPSET + IS_SFP, f"pcb/{PCB}_init.c": INIT},
    "machines.json, sds_settings": {"machines.json": REGISTRY, f"pcb/{PCB}.c": CHIPSET + SDS_SETTINGS, f"pcb/{PCB}_init.c": INIT},
}
WANT = {
    "name": "poe_2g040210gsm", "model": MODEL, "chip": "RTL8372", "factory_mac_at": "0x1FC000", "reset_gpio": 48,
    "flash": {"size": "2M", "jedec": "ef40"},
    "ports": [{"phys": 4, "front": "1"}, {"phys": 5, "front": "2"}, {"phys": 6, "front": "3"}, {"phys": 7, "front": "4"},
              {"phys": 8, "front": "5", "sfp": {"slot": 1, "detect_gpio": 38, "los_gpio": None, "i2c": [39, 40], "module": None}},
              {"phys": 3, "front": "6", "sfp": {"slot": 2, "detect_gpio": 37, "los_gpio": None, "i2c": [41, 40], "module": None}}],
    "chips": [{"type": "rtl8238b", "i2c": [47, 46], "addr": "0x20"}],
}
COPPER = {
    "n_10g": STRUCT % """.log_to_phys_port = {0, 0, 0, 5, 1, 2, 3, 4, 6},
	.is_sfp = {0, 0, 0, 0, 0, 0, 0, 0, 0},
	.n_10g = 1,""",
    "EPHY_RTL8261BE": STRUCT % """.log_to_phys_port = {NOP, NOP, NOP, 5, 1, 2, 3, 4, 6},
	.sds_settings[0] = EPHY_RTL8261BE(PHY_ADDR_RTL8261BE_MAC3_DEFAULT, GPIO_NA, rtl8261be_settings),
	.sds_settings[1] = EPHY_RTL8221B(PHY_ADDR_RTL8221B_DEFAULT, GPIO_NA),""",
}
WANT_COPPER = {"ports": WANT["ports"][:4] + [{"phys": 3, "front": "5", "speed": "10g"}, {"phys": 8, "front": "6"}]}
TREES = {**{form: (files, WANT) for form, files in FORMS.items()},
         **{f"a 10G copper port, {form}": ({"machines.json": REGISTRY, f"pcb/{PCB}.c": CHIPSET + c}, WANT_COPPER) for form, c in COPPER.items()},
         "no machines": ({}, None)}
SECOND = "#define MACHINE_CHIPSET RTL8373\n" + STRUCT % """.log_to_phys_port = {5, 6, 7, 8, 1, 2, 3, 4, NOP},%s"""
NO_PIN = {"type": "rtl8224", "comment": "the RTL8373 path's PHYs; not modelled yet"}
# What a machine with an RTL8224 says of it, and what its board file has then
SECOND_CHIP = {
    "on GPIO37": ("\n\t.sds_settings[0] = EPHY_RTL8224(GPIO37),", {"type": "rtl8224", "reset_gpio": 37}),
    "on GPIO38, with spaces": ("\n\t.sds_settings[0]=EPHY_RTL8224( GPIO38 ) ,", {"type": "rtl8224", "reset_gpio": 38}),
    "GPIO_NA": ("\n\t.sds_settings[0] = EPHY_RTL8224(GPIO_NA),", NO_PIN),
    "only in a comment": ("\n\t// .sds_settings[0] = EPHY_RTL8224(GPIO37),", NO_PIN),
    "from before sds_settings": ("", NO_PIN),
}
LIST = "| Brand | Type | Managed | PCB | Flash | Ports |\n|---|---|---|---|---|---|\n"
PAGE = "# The board\n\n| Brand | Type | Managed | PCB | Flash | Chip RTL |\n|---|---|---|---|---|---|\n"
DEVICES, PCB_PAGE = "doc/supported_devices.md", "doc/devices/PCB-SWTG024AS-V2.1.1_19023.md"
V210 = "| Sodola | SL902-SWTG024AS | Yes | [PCB-SWTG024AS-V2.1.0_19023](devices/PCB-SWTG024AS-V2.1.0_19023.md) | 2M | 4 + 2 |\n"
V211 = "| Sodola | SL902-SWTG024AS | No | [the newer one](devices/PCB-SWTG024AS-V2.1.1_19023.md) | %s | 4 + 2 |\n"
OTHER = "| Sodola | SL902-SWTGW124AS | Yes | [PCB-SWTG024AS-V2.1.1_19023](devices/PCB-SWTG024AS-V2.1.1_19023.md) | 2M | 4 + 2 |\n"
ASSUMED = {"size": "2M", "jedec": "ef40", "comment": "assumed: the source doesn't say"}
# What the pages say of a Sodola SL902-SWTG024AS on the PCB V2.1.1, and the flash its board file should have then
FLASH = {
    "no pages": ({}, ASSUMED),
    "two PCBs, this one 0.5M": ({DEVICES: LIST + OTHER + V210 + V211 % "0.5M"}, ("512K", DEVICES)),
    "nothing in the list, 16M on the PCB's page": ({DEVICES: LIST + V210 + V211 % "", PCB_PAGE: PAGE + V211 % "16M"}, ("16M", PCB_PAGE)),
    "both the same": ({DEVICES: LIST + V211 % "1M", PCB_PAGE: PAGE + V211 % "1 MB (Winbond 25Q)"}, ("1M", DEVICES)),
    "4 Mbit / 512 KB stock": ({PCB_PAGE: PAGE + V211 % "4 Mbit / 512 KB stock"}, ("512K", PCB_PAGE)),
    "W25Q40 (512 KiB)": ({PCB_PAGE: PAGE + V211 % "W25Q40 (512 KiB)"}, ("512K", PCB_PAGE)),
    "only a chip's name": ({DEVICES: LIST + V210 + V211 % "PUYA P25D40SH"}, ASSUMED),
    "the list 512K, the page 2M": ({DEVICES: LIST + V211 % "512K", PCB_PAGE: PAGE + V211 % "2M"}, ASSUMED),
    "the brand in its type, too": ({DEVICES: LIST + (V211 % "4M").replace("| SL902", "| Sodola-SL902")}, ("4M", DEVICES)),
    "another model on this PCB": ({DEVICES: LIST + OTHER}, ASSUMED),
    "the model on two others": ({DEVICES: LIST + V210 + V210.replace("V2.1.0", "V2.0")}, ASSUMED),
    "the model on one other PCB": ({DEVICES: LIST + V210}, ("2M", DEVICES)),
}
failures = 0


def check(cond, msg):
    global failures
    print(("PASS  " if cond else "FAIL  ") + msg)
    failures += not cond


def draft_all(rtlpg, out):
    """mkboard.py --all: how it went, and {file: board}."""
    r = subprocess.run([sys.executable, os.path.join(HERE, "../../tools/mkboard.py"), rtlpg, "--all", "-d", out],
                       capture_output=True, text=True)
    return r, {path: json.load(open(path)) for path in glob.glob(os.path.join(out, "*.json"))}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rtlsim", default=os.path.join(HERE, "../../build/rtlsim"))
    ap.add_argument("--rtlpg")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="rtlsim-boards-") as d:
        image = os.path.join(d, "fw.bin")
        with open(image, "wb") as f:
            f.write(IMAGE)
        for n, (form, (files, want)) in enumerate(TREES.items()):
            tree, out = os.path.join(d, f"tree{n}"), os.path.join(d, f"boards{n}")
            os.makedirs(os.path.join(tree, "machine/pcb"))
            os.makedirs(os.path.join(tree, "doc"))
            said = LIST + "| MokerLink | POE-2G040210GSM | Yes | | 16M | 4 + 2 |\n"
            for name, text in {"../rtl837x_pins.h": PINS, f"../{DEVICES}": said, **files}.items():
                with open(os.path.join(tree, "machine", name), "w") as f:
                    f.write(text)
            r, boards = draft_all(tree, out)
            if not files:
                check(r.returncode and "no machines" in r.stderr, "a tree without machines is an error")
                continue
            if r.returncode or len(boards) != 1:
                check(False, f"{form}: no board: {(r.stdout + r.stderr).strip()[-300:]}")
                continue
            (path, got), = boards.items()
            wrong = {k: got.get(k) for k in want if got.get(k) != want[k]}
            check(not wrong, f"{form}: the board" + (f" has {wrong}" if wrong else ""))
            r = subprocess.run([a.rtlsim, "--image", image, "--cycles", "1000", "--quiet", "--board", path],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            check(r.returncode == 2, f"{form}: rtlsim takes it" + (f": {r.stderr.strip()}" if r.returncode != 2 else ""))
        for n, (case, (line, want)) in enumerate(SECOND_CHIP.items()):
            tree = os.path.join(d, f"second{n}")
            os.makedirs(os.path.join(tree, "machine/pcb"))
            for path, text in {"rtl837x_pins.h": PINS, "machine/machines.json": REGISTRY, f"machine/pcb/{PCB}.c": SECOND % line}.items():
                with open(os.path.join(tree, path), "w") as f:
                    f.write(text)
            r, boards = draft_all(tree, os.path.join(d, f"second-boards{n}"))
            got = [b["chips"] for b in boards.values()]
            check(got == [[want]], f"an RTL8224's reset pin, {case}: {got or r.stderr.strip()[-300:]}")
        for n, (case, (pages, want)) in enumerate(FLASH.items()):
            tree, out = os.path.join(d, f"flash{n}"), os.path.join(d, f"flash-boards{n}")
            registry = json.dumps([{"machine": "SODOLA_SL902_SWTG024AS", "friendly_name": "Sodola SL902-SWTG024AS", "pcb": "PCB_SWTG024AS_V2_1_1_19023"}])
            for path, text in {"rtl837x_pins.h": PINS, "machine/machines.json": registry,
                               "machine/pcb/PCB_SWTG024AS_V2_1_1_19023.c": CHIPSET + SDS_SETTINGS, **pages}.items():
                os.makedirs(os.path.dirname(os.path.join(tree, path)), exist_ok=True)
                with open(os.path.join(tree, path), "w") as f:
                    f.write(text)
            r, boards = draft_all(tree, out)
            got = [b["flash"] for b in boards.values()]
            if want is not ASSUMED:
                want = {"size": want[0], "jedec": "ef40", "comment": f"from RTLPlayground's {want[1]}"}
            check(got == [want], f"flash, {case}: {want['size']}{', assumed' if want is ASSUMED else ''}"
                  + (f"; not {got or r.stderr.strip()[-300:]}" if got != [want] else ""))
        r = subprocess.run([sys.executable, os.path.join(HERE, "../../tools/mkboard.py"), tree, "SODOLA_SL902_SWTG024AS", "--flash", "8M"],
                           capture_output=True, text=True)
        check('"size": "8M"' in r.stdout and "comment" not in json.loads(r.stdout)["flash"], f"flash, {case}, and --flash 8M: 8M")
        if a.rtlpg:
            r, boards = draft_all(a.rtlpg, os.path.join(d, "rtlpg"))
            bad = [b["name"] for b in boards.values() if not b["ports"] or any("sfp" in p and not p["sfp"]["i2c"] for p in b["ports"])]
            check(r.returncode == 0 and boards and not bad, f"{a.rtlpg}: {len(boards)} machines, each with its ports, its cages wired"
                  + (f"; {r.stderr.strip()[-300:]}; without: {bad}" if r.returncode or bad else ""))
    print("test_mkboard: " + ("ALL PASS" if not failures else f"{failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
