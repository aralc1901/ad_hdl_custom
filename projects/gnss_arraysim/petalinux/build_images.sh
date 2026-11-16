#!/usr/bin/env bash
set -euo pipefail

# Usage: build_images.sh /absolute/petalinux-project /absolute/system.bit
[[ $# == 2 ]] || { echo "Usage: $0 PROJECT_DIR BITSTREAM" >&2; exit 2; }
project=$(realpath "$1")
bitstream=$(realpath "$2")
[[ -d $project/project-spec && -f $bitstream ]] || { echo "Missing project or bitstream" >&2; exit 2; }
command -v petalinux-build >/dev/null
command -v petalinux-package >/dev/null
cd "$project"
petalinux-build
images="$project/images/linux"
for image in zynqmp_fsbl.elf pmufw.elf bl31.elf u-boot.elf image.ub; do
  [[ -s $images/$image ]] || { echo "Missing build output: $images/$image" >&2; exit 1; }
done
petalinux-package --boot --fsbl "$images/zynqmp_fsbl.elf" \
  --pmufw "$images/pmufw.elf" --atf "$images/bl31.elf" \
  --u-boot "$images/u-boot.elf" --fpga "$bitstream" --force
[[ -s $images/BOOT.BIN ]] || { echo "BOOT.BIN was not produced" >&2; exit 1; }
sha256sum "$images/BOOT.BIN" "$images/image.ub" "$bitstream" > "$images/gnss-images.sha256"
printf 'Images ready in %s\n' "$images"
