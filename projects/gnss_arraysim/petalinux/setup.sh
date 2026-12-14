#!/usr/bin/env bash
set -euo pipefail

# Usage: setup.sh /absolute/hardware.xsa /absolute/petalinux-project
[[ $# == 2 ]] || { echo "Usage: $0 XSA PROJECT_DIR" >&2; exit 2; }
xsa=$(realpath "$1")
project=$(realpath -m "$2")
script_dir=$(cd -- "$(dirname -- "$0")" && pwd)
repo_root=$(realpath "$script_dir/../../..")
[[ -f $xsa && $xsa == *.xsa ]] || { echo "Missing XSA: $xsa" >&2; exit 2; }
command -v petalinux-create >/dev/null
command -v petalinux-config >/dev/null
[[ ! -e $project || -d $project/project-spec ]] || { echo "Directory is not a PetaLinux project: $project" >&2; exit 2; }
if [[ ! -d $project/project-spec ]]; then
  mkdir -p "$(dirname "$project")"
  (cd "$(dirname "$project")" && petalinux-create --type project --template zynqMP --name "$(basename "$project")")
fi

cd "$project"
petalinux-config --get-hw-description "$xsa" --silentconfig
recipe=project-spec/meta-user/recipes-apps/gnss-hw-tests
mkdir -p "$recipe/files"
cp "$repo_root/projects/gnss_arraysim/zcu102/"capture_{tone,gaussian,prn,beam}.py "$recipe/files/"
cp "$repo_root/projects/gnss_arraysim/zcu102/"{arraygen_reference.py,beam_config.example.json} "$recipe/files/"
cp "$script_dir/run_hw_tests.py" "$recipe/files/"
cp "$script_dir/gnss-hw-tests.bb" "$recipe/gnss-hw-tests.bb"

rootfs=project-spec/meta-user/conf/user_rootfsconfig
# PetaLinux 2022.2 uses user_rootfsconfig to expose recipe packages.
touch "$rootfs"
for entry in CONFIG_gnss-hw-tests CONFIG_python3; do
  grep -qxF "$entry" "$rootfs" || printf '%s\n' "$entry" >> "$rootfs"
done
petalinux-config -c rootfs --silentconfig
printf 'Configured %s from %s\n' "$project" "$xsa"
printf 'Review rootfs type and generated device tree before building.\n'
