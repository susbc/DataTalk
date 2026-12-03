#!/usr/bin/env bash
set -euo pipefail
umask 022

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
project_root=$(cd -- "$script_dir/../.." && pwd)
version=$(tr -d '[:space:]' < "$project_root/VERSION")
onedir="$project_root/dist/text2sql-agent"

if [[ $(uname -s) != Linux ]]; then
    echo 'Build the Debian installer on Linux.' >&2
    exit 1
fi
arch=$(dpkg --print-architecture)
case "$arch" in
    amd64) elf_machine='Advanced Micro Devices X86-64' ;;
    arm64) elf_machine=AArch64 ;;
    *)
        echo "Unsupported Debian package architecture: $arch" >&2
        exit 1
        ;;
esac
if [[ ! -x "$onedir/text2sql-agent" || ! -d "$onedir/_internal" ]]; then
    echo 'Run PyInstaller with text2sql.spec before building the Debian installer.' >&2
    exit 1
fi
actual_machine=$(LC_ALL=C readelf -h "$onedir/text2sql-agent" | sed -n 's/^ *Machine: *//p')
if [[ "$actual_machine" != "$elf_machine" ]]; then
    echo "The frozen launcher has architecture '$actual_machine', expected '$elf_machine'." >&2
    exit 1
fi
dpkg --validate-version "$version"

# Inspect the payload's version requirements, including bundled native extensions.
# Do not inherit the packaging host's libc version or guess from wheel filenames.
glibc_floor=$(
    find "$onedir" -type f -print0 |
        while IFS= read -r -d '' payload; do
            if IFS= read -r -n 4 magic < "$payload" && [[ "$magic" == $'\x7fELF' ]]; then
                LC_ALL=C readelf --wide --version-info "$payload"
            fi
        done |
        awk '
            /Version needs section/ { required = 1; next }
            /^Version .* section/ { required = 0 }
            required {
                for (field = 1; field < NF; field++) {
                    if ($field == "Name:" && $(field + 1) ~ /^GLIBC_[0-9]+\.[0-9]+(\.[0-9]+)?$/) {
                        print substr($(field + 1), 7)
                    }
                }
            }
        ' | LC_ALL=C sort -V | tail -n 1
)
if [[ -z "$glibc_floor" ]]; then
    echo 'Unable to determine the glibc requirement of the frozen payload.' >&2
    exit 1
fi

build_dir=$(mktemp -d)
trap 'rm -rf -- "$build_dir"' EXIT
package_dir="$build_dir/pkg"
payload_dir="$package_dir/opt/text2sql-agent"
output="$project_root/dist/text2sql-agent-$version-linux-$arch.deb"
mkdir -p "$package_dir/DEBIAN" "$payload_dir" "$package_dir/usr/bin"
cp -a "$onedir/." "$payload_dir/"
ln -s /opt/text2sql-agent/text2sql-agent "$package_dir/usr/bin/text2sql-agent"
install -Dm 0644 "$script_dir/text2sql-agent.desktop" \
    "$package_dir/usr/share/applications/text2sql-agent.desktop"
install -Dm 0644 "$project_root/assets/logo_icon.png" \
    "$package_dir/usr/share/icons/hicolor/128x128/apps/text2sql-agent.png"
install -Dm 0644 "$script_dir/../README_FIRST_RUN.txt" \
    "$package_dir/usr/share/doc/text2sql-agent/README_FIRST_RUN.txt"
installed_size=$(du -sk "$package_dir/opt" "$package_dir/usr" | awk '{ total += $1 } END { print total }')

cat > "$package_dir/DEBIAN/control" <<EOF
Package: text2sql-agent
Version: $version
Architecture: $arch
Section: utils
Priority: optional
Maintainer: DataTalk <susbc@users.noreply.github.com>
Installed-Size: $installed_size
Depends: libc6 (>= $glibc_floor)
Recommends: xdg-utils
Homepage: https://github.com/susbc/text2sql_agent
Description: DataTalk natural-language SQL desktop application
 Generate and execute SQL from a browser-based workspace backed by a local launcher.
EOF

# Use xz compression so older dpkg versions can unpack the installer.
dpkg-deb -Zxz --root-owner-group --build "$package_dir" "$output"
