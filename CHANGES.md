# What this branch adds to sirmick's main

The simulator is [sirmick's](https://github.com/sirmick/ovs-rtlpg). This branch, `main-itg`, is its `main` (`b339f7b`)
with the changes below. Each is on a branch of its own, so that any of them can go there alone. All start from that
`main`, but for those that go on top of another change. The last column has the pull requests that are open there.

A firmware test that comes out differently on this branch than on `main` should be explained by a line of this table. If
none does, the fault is likely in this branch.

**What the simulated switch does**

| Change | What a test may see | Branch | Pull request |
|---|---|---|---|
| Each switch's loop probes carry an ID of its own | two switches joined by one cable no longer report a loop and block it | `rldp-own-id` | [#1](https://github.com/sirmick/ovs-rtlpg/pull/1) |
| Hosts stay known when Open vSwitch connects anew | they stay in the `l2` table, and their traffic isn't flooded | `l2-stays-on-reconnect` | [#2](https://github.com/sirmick/ovs-rtlpg/pull/2) |
| A flood buys the firmware no extra time | with `--nic` or `--ofp`, it keeps to real time under load and has less time for each frame | `pace-real-time` | |
| Many new hosts are learned together | 2,000 at once take 0.01 s, not 6.7 s | `learn-burst`, on top of `l2-stays-on-reconnect` | |
| After a power cut, the flash's read command is as at the first power-on | SFR `0xb1` reads `0x0b`, not 0 | `powercut-read-command` | |
| BPDUs, LACP and LLDP frames go where the firmware has the chip send them: to the CPU alone, or nowhere | the other ports no longer get a neighbour's frames, LACP's not even while LACP is off; the firmware gets them without a VLAN tag, and also from a port for tagged frames only or one that STP blocks; their sender is learned as before | `trap-reserved-frames` | |
| A port in spanning tree's learning state learns | the `l2` table has who sent something in the seconds before the port opens, and what is for them goes to that port alone from the first frame on, not to all. An address that was known at another port moves to the learning one, which passes nothing on yet: so a loop can cut a host off, as on a real switch | `learning-state`, on top of `trap-reserved-frames` | |
| IGMP reaches the firmware from a port that spanning tree has closed, too | with `igmp on`, a membership report that comes in on a disabled, blocking or learning port gets to the firmware, which has to drop it itself. RTLPlayground's does since 2026-11-09; one from before puts the closed port into the report's group | `closed-port-igmp`, on top of `learning-state` | |
| A trunk group (LAG), static or by LACP, is one link | two cables between two switches are no loop anymore; a Linux bond gets a broadcast once; either cable can be pulled; a CPU's frame for a port without a link is counted as dropped | `trunk-groups`, on top of `trap-reserved-frames` | |
| A port that the firmware switches off has no link, at either end | `port N off` takes the port down on Open vSwitch, so that a host or switch on it sees its cable go; as the firmware starts, every copper port is down for a moment; with `--nic` the wire is dead meanwhile | `port-off` | |
| A copper port's PHY has the link's speed and duplex | the web page and the CLI no longer show every copper port as half duplex, nor LLDP to the neighbour; before the object model, `port N show` has the right speed, or that the link is down | `phy-status`, on top of `port-off` | |
| A copper port links at the best that both ends of its cable offer | the firmware's speed and duplex setting changes the link, and there is none if the other end doesn't have that speed: with `--ofp` the port is down for its peer then; `port N show` lists what the other end offers, and says of a port that nobody has set that negotiation is on; a cable test takes the link down until it ends; the 2.5G ports no longer link at 5G or 10G | `phy-negotiation`, on top of `phy-status` | |
| An SFP cage's port links only with a module in the cage that the firmware has set up | with a firmware that leaves the port's SerDes off, such as a build for another board, the port has no link and is down for its peer, where it had one whatever the firmware did. So it is with the cage empty, and until the firmware has read the module | `sfp-link`, on top of `phy-negotiation` | |
| ... and only at the speed that the cable's other end has | a firmware that takes a module for another kind, or is told to set its port to another speed, has no link there, at either end, where any speed would do. The other end has the speed that `--link` gives it, and without one what the module in the cage is made for. So a link never comes before the firmware has read a 10G module, though it leaves an empty cage's SerDes on, at 1G | `sfp-speed`, on top of `sfp-link` | |
| A port can be down at its own end alone | behind a module for copper (`tools/mksfp.py --copper`), or with its MAC's link forced down (register `0x6344`, and 4 on for each port), the firmware says that the port is down and nothing gets through, but what is on it keeps its link, where it lost it, or nothing happened. And with such a module the port links at the module's speed, whatever the cable's other end has | `one-end-down`, on top of `sfp-speed` | |
| A restart forgets what nobody saved | after the firmware's own restart, or `--control`'s `reset`, the switch's registers, VLANs and addresses are as at power-on: a mirror, a limit or a VLAN that was set and not saved is gone, where it stayed until a power cut. An SFP cage's port is down until the firmware has set it up again | `reset-forgets`; the cage's port `reset-cage-link`, on top of that and `sfp-link` | |
| The firmware's clock keeps time while the processor sleeps | it ran 0.4 % slow asleep, about 1 s in 5 minutes with RTLPlayground's firmware; `--control` was exact before | `sleep-keeps-time` | |
| The port counters count | the firmware's statistics show each port's frames and bytes, in and out, to the frame as the hosts have them; a chip reset starts them from 0, also what `stat set` put there; which frames were multicast, their sizes, errors and drops still read 0, and with `--control` nothing counts by itself, as before | `port-counters` | |
| A port has 52 counters, and the next port's follow | the last three of the 55 that RTLPlayground's `/counters.json` and `state.port.N.mib` have for each port are the next port's first ones, as on an RTL8372, where they read 0; `stat set` has the counters 0 to 51 | `counters-next-port`, on top of `port-counters` | |
| A port that loses its link forgets the addresses it learned | the firmware's `l2` no longer lists hosts behind a pulled cable; a host whose cable goes to another port is reached there at once, where it took half a minute or more, even if all that it sent is one frame that came in before Open vSwitch told of the link. Not while the firmware has the chip keep them (`L2_CTRL`, bit 4) | `link-down-forgets` | |
| A trunk group (LAG) keeps the addresses it learned until its last link goes | with one of its cables pulled, the firmware still lists the hosts behind the group, and a frame to one that says nothing no longer goes out of every port. With LACP the firmware takes that port out of the group, and then the chip forgets the port's addresses, so such a frame does go out of every port, and arrives; it went into the pulled cable | `trunk-link-down`, on top of `trunk-groups`, `link-down-forgets` and `l2-stays-on-reconnect` | |
| A read of the address table with the clear bit set deletes what it reads | the bit by which a firmware deletes an entry (`0x5cb0`, bit 18) counts for a read after it, too, as on an RTL8372: what is at that very place is given, and is gone, a static address as well. So with a firmware that leaves it set when a multicast group has gone, such as RTLPlayground's `main`, the command `l2` has the switch forget all the addresses that it lists. Test control's `checks` names each one (`read-clears`) | `read-with-clear`, on top of `chip-tests` | |
| `--stale-flush N`: every Nth flush takes the ports of the one before | nothing without the option. With it, a flush whose ports and go come in one write (`0x53d4`) takes the ports that the register had before, as an RTL8372 does one in seven to one in three times. Those that were meant keep their addresses, and frames go to a computer's old place. It goes right when the firmware writes the ports first. Test control's `checks` names each one that took other ports (`stale-flush`) | `stale-flush`, on top of `readme-options` and `chip-tests` | |
| The switch's own broadcasts stay off a port that spanning tree blocks | with two cables to a neighbour, one of them blocked, its hosts get such a broadcast once, not twice; and the neighbour doesn't take the blocked cable for the way to the switch, which could cut its hosts off from the web page. What the firmware sends to a port by name, such as BPDUs, still leaves. In test control the web answer to `stp on`, which closes the page's own port for 3 s, comes about 5 s later, no longer at once; with `--ofp` its first part did | `own-frames-stp`, on top of `chip-tests` | |
| The switches of a `--topo` network have MACs that differ before the last digit, where the firmware's BPDUs have the port's number | with three or more in a row and spanning tree on, the firmware of the far one can be reached, where the root's BPDUs could have its MAC and move it to the wrong cable. On the default board the second switch's MAC now ends in 17 and the third's in 27, not in 06 and 05, so that without a priority the first switch in the file is the root, where the last one was | `topo-addresses` | |
| Rate limits and storm control hold | with `--ofp`, a port takes in, sends out and floods no more than the firmware's `bw` and `storm` settings say, which changed nothing before; a port that drops what is over its limit lets 64 KB in at once, as an RTL8372 does; `--print-flows` has the meters first | `port-limits`, on top of `multicast-tests`, `l2-stays-on-reconnect` and `trap-reserved-frames` | |
| A mirror port gets its copies | with `--ofp`, the port that the firmware's `mirror` names gets what the others receive or send, each frame once and tagged as an RTL8372 has it, also with several copied ports or in a trunk group, where it got nothing before; a limit on what that port sends out drops copies after 64 KB at once, and none of its other frames until a quarter of a second's worth; and while loop detection is off, a frame with its EtherType, 0x8899, to an address that is trapped goes to the CPU | `port-mirror`, on top of `port-limits` | |
| Typed characters come in at the serial line's speed, the first one too | a long line that is typed at once arrives whole, and so does a command that is typed at the first prompt; RTLPlayground before the object model lost 16 characters of every line of 40, now and then of a shorter one, and often the first command, when something was connected to a port | `serial-speed` | |
| The chip counts the addresses it has learned | `stat`, `state.port.N.macs` and the web page's "Devices learned" show each port's, where they said 0 | `learned-count` | |
| The chip has a new random number only when the firmware asks for one | a firmware that forgets to ask gets the last one again, so that two logins to the web page share an ID; before, every read gave another. RTLPlayground always asks. The number has 48 bits, not 64 | `random-when-asked` | |
| Hundreds of hosts that come or go at once don't freeze the switch | with `--ofp`, the whole simulated switch, its console too, could stand still for 10 s and more, again and again, when some hundred hosts were learned or forgotten at the same time, as in a flood of addresses: rtlsim and Open vSwitch each waited for the other to read. With 2,000 hosts that all say something each second, twelve switches at once, `main` stood still in 10 of 15 runs of half a minute, twice and for 10 s or more, and knew 128 to 1,874 of them at the end | `read-while-sending`, on top of `l2-stays-on-reconnect` | |
| A setting loses no frame that it doesn't concern | with `--ofp`, all of a setting's rules reach Open vSwitch in one step. On a busy machine, broadcasts between other ports could get lost while spanning tree closed or opened a port, and all that a copied port sends while its mirror was switched on or off: with eight switches at once, 259 of 165,241 broadcasts in 640 changes of one port | `rules-at-once`, on top of `l2-stays-on-reconnect` and `read-while-sending` | |

**Using it**

| Change | Branch | Pull request |
|---|---|---|
| `tools/mkboard.py` reads RTLPlayground's `machine/machines.json` | `mkboard-registry` | [#3](https://github.com/sirmick/ovs-rtlpg/pull/3) |
| Board files for 41 more machines; front ports 5 and 6 put right in ZOERAX_HG0402XG and HASIVO_S600W_4GT_2XGT_SE | `board-files`, on top of `mkboard-registry` | |
| The flash size in a board file is the one on RTLPlayground's pages, where `tools/mkboard.py` reads it now; it was assumed to be 2 MB, which was wrong in 21 files. Ten of them have 512 KB, with which RTLPlayground's firmware can't be updated from its web page | `flash-sizes`, on top of `board-files` | |
| Board files for the six machines RTLPlayground has added since | `board-files-2`, on top of `flash-sizes` | |
| `--control`: a bad number is an `err` reply, and a client that goes away ends rtlsim with exit code 0 | `control-bad-number` | |
| `--link` and test control's `link` name the best speed of a cable's other end, and with `10m-half` and `100m-half` one that has half duplex only; a board file's `"speed": "10g"` is a copper port with a 10G PHY | `phy-negotiation` | |
| What `rtlswitch.py` and the switch VM have on an SFP cage's port comes with a module, and rtlsim says so if there is a cable in an empty cage | `sfp-link` | |
| `tools/mksfp.py` makes modules for 2.5G and 100M, too, and those of `rtlswitch.py` and the switch VM are for the speed that `--link` or `SFP1=` has; `--link PORT=up` is a cable without a speed | `sfp-speed` | |
| Options that can't be right are refused: `--flash-size 0`, `--link x=1g`, `--ageing 70000`, `--early-reset-hang` without `--switch-init`; an image larger than the flash is named | `options-say-so` | |
| `rtlswitch.py --topo`: a board's module is found for every switch, and a name that is too long is refused | `topo-modules-and-names` | |
| `rtlswitch.py`: every pulled cable is out for the firmware, where on a busy machine Open vSwitch could miss one for good. Its namespace has an address now, `lo`'s, and then it doesn't | `pulled-cable` | |
| `rtlswitch.py --topo`: a cable between two switches is pulled, and put in again, at both ends. Before, the switch at the far end could see it a quarter of a second late when others ran on the computer, and a cable pulled at one end couldn't be put in at the other | `cable-both-ends`, on top of `topo-modules-and-names` | |
| `OVS_PREFIX` has `rtlswitch.py` and the tests start another Open vSwitch than the installed one, and `OVS_SRC` builds the switch VM with one: a newer version, or [ours](https://github.com/IvanTheGeek/ovs/tree/main-itg), which has fixes for the faults that we found in it | `other-ovs` | |
| `tools/mcprobe.py` runs on rtlsim again | `mcprobe-prompt` | |
| The switch VM is built on Alpine 3.24 | `vm-alpine` | |
| The switch VM's build doesn't fail at random on a Docker host with ZFS | `vm-root-size` | |
| README: every option, and what rtlsim exits with | `readme-options`, on top of `options-say-so` | |
| README: the firmware's default address | `readme-address` | |
| README: what to install, a first command that stays at the prompt, and commands that RTLPlayground's own firmware has | `readme-first-try` | |
| [doc/what-is-modelled.md](doc/what-is-modelled.md): every part of the chip, and how sure its model is | `doc-how-sure`, on top of `design-what-is-built` | |
| DESIGN.md and doc/igmp-multicast.md say what is built, not what was planned | `design-what-is-built`, on top of `trap-reserved-frames` | |

**Tests for what was there already**

| Change | Branch | Pull request |
|---|---|---|
| `tests/chip`: the VLAN and address tables, the flash's commands, and where the CPU's frames go | `chip-tests` | |
| `tests/chip`: Open vSwitch's flows follow the address table, whichever way the firmware changes it | `flows-follow-table`, on top of `read-with-clear` and `link-down-forgets` | |
| `tests/multicast`: where an IP multicast stream goes | `multicast-tests`, on top of `trunk-groups` | |
| `tests/cpu`: the 8051's timers to the cycle, asleep and awake, and its extra interrupts. Two faults in what RTLPlayground doesn't use are fixed with it: a split Timer 0 stood still in a sleep, and an extra interrupt didn't end one | `cpu-tests`, on top of `sleep-keeps-time` | |
| `tests/fw/test_control.py` on a firmware whose serial ring drops what finds it full: the paste overruns a ring of any size, and the check's line says whether the ring wraps or drops. With RTLPlayground's ring of 16 it pastes and expects what it did | `ring-that-drops` | |

`make test` has a test for each change, but for the VM and the last three under "Using it". The firmware tests that go
with some of them are in [IvanTheGeek/rtlpg-tests](https://github.com/IvanTheGeek/rtlpg-tests), on its branch of the
same name. The tests of `make test` wait for what they need, not for a time that should be enough, so a busy machine
only makes them slower.

Our changes are under the same MIT license as the rest ([LICENSE](LICENSE)). `third_party/mame/`, which we don't change,
stays under its own, BSD-3-Clause.

Written and tested with Claude Opus 5.6; `ring-that-drops` with Claude Fable 5.2.
