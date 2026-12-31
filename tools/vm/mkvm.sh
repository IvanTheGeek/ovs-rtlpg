#!/bin/sh
# mkvm.sh - build build/vm/rtlsw.qcow2: a small Alpine VM that is one
# simulated switch (tools/vm/README.md).
#
#   tools/vm/mkvm.sh [FIRMWARE.bin]
#
# FIRMWARE defaults to $FW_IMAGE, else the newest SWTG024AS compact build in
# $RTLPG (~/src/RTLPlayground). Everything happens in an alpine container
# (Docker), unprivileged.
#
# OVS_SRC=DIR builds the VM's Open vSwitch from the source in DIR, where it has
# Alpine's package otherwise. The result is kept in build/vm for the next time.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
TOP=$(cd "$HERE/../.." && pwd)
RTLPG=${RTLPG:-$HOME/src/RTLPlayground}
FW=${1:-${FW_IMAGE:-$(ls -t "$RTLPG"/output/SWGT024_V2_0_UNMANAGED-compact/rtlplayground-v*-compact.bin 2>/dev/null | head -1)}}
[ -f "$FW" ] || { echo "mkvm: no firmware image (give one, or set FW_IMAGE)" >&2; exit 1; }
OUT=$TOP/build/vm
mkdir -p "$OUT"
cp "$FW" "$OUT/firmware.bin"
echo "mkvm: firmware $(basename "$FW")"
[ -d "$RTLPG" ] || { RTLPG=$OUT/no-rtlpg; mkdir -p "$RTLPG"; }	# docker would make it, owned by root
if [ -n "${OVS_SRC:-}" ]; then
	OVS_SRC=$(cd "$OVS_SRC" && pwd)
	[ -f "$OVS_SRC/configure.ac" ] || { echo "mkvm: no source of Open vSwitch in $OVS_SRC" >&2; exit 1; }
	[ ! -f "$OVS_SRC/config.status" ] || { echo "mkvm: $OVS_SRC was built in, for this host: make distclean there first" >&2; exit 1; }
fi
docker run --rm ${OVS_SRC:+-v "$OVS_SRC:/ovs:ro"} \
	-v "$TOP:/src:ro" -v "$RTLPG:/rtlpg:ro" -v "$OUT:/fw:ro" -v "$OUT:/out" \
	"alpine:${ALPINE:-3.24}" sh /src/tools/vm/build-inside.sh
