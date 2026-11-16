#!/usr/bin/env bash
set -euo pipefail

# Copies to an ordinary staging directory; does not format or mount a device.
[[ $# == 2 ]] || { echo "Usage: $0 PROJECT_DIR STAGING_DIR" >&2; exit 2; }
project=$(realpath "$1")
stage=$(realpath -m "$2")
images="$project/images/linux"
[[ -s $images/BOOT.BIN && -s $images/image.ub ]] || { echo "Build images first" >&2; exit 2; }
mkdir -p "$stage"
cp "$images/BOOT.BIN" "$images/image.ub" "$stage/"
[[ ! -f $images/boot.scr ]] || cp "$images/boot.scr" "$stage/"
[[ ! -f $images/gnss-images.sha256 ]] || cp "$images/gnss-images.sha256" "$stage/"
printf 'Staged boot files in %s; copy to the SD boot partition after checking boot mode/rootfs.\n' "$stage"
