#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
project_root=$(cd -- "$script_dir/../.." && pwd)
version=$(tr -d '[:space:]' < "$project_root/VERSION")
onedir="$project_root/dist/text2sql-agent"
output="$project_root/dist/text2sql-agent-$version-linux-x86_64.AppImage"

if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
    echo 'Build the AppImage on Linux x86_64.' >&2
    exit 1
fi
if [[ ! -x "$onedir/text2sql-agent" || ! -d "$onedir/_internal" ]]; then
    echo 'Run PyInstaller with text2sql.spec before building the AppImage.' >&2
    exit 1
fi

build_dir=$(mktemp -d)
trap 'rm -rf -- "$build_dir"' EXIT
app_dir="$build_dir/DataTalk.AppDir"
mkdir -p "$app_dir/usr/bin"

# Keep the frozen executable and its bundled libraries in their original layout.
cp -a "$onedir/." "$app_dir/usr/bin/"
install -m 0755 "$script_dir/AppRun" "$app_dir/AppRun"
install -m 0644 "$script_dir/text2sql-agent.desktop" "$app_dir/text2sql-agent.desktop"
install -m 0644 "$project_root/assets/logo_icon.png" "$app_dir/text2sql-agent.png"
install -m 0644 "$script_dir/../README_FIRST_RUN.txt" "$app_dir/README_FIRST_RUN.txt"

tool="$build_dir/appimagetool-x86_64.AppImage"
runtime="$build_dir/runtime-x86_64"
curl --fail --silent --show-error --location --retry 3 -o "$tool" \
    https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-x86_64.AppImage
curl --fail --silent --show-error --location --retry 3 -o "$runtime" \
    https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64
printf '%s  %s\n' \
    ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0 "$tool" \
    2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d "$runtime" \
    | sha256sum --check
chmod +x "$tool"

APPIMAGE_EXTRACT_AND_RUN=1 ARCH=x86_64 VERSION="$version" "$tool" \
    --no-appstream --runtime-file "$runtime" "$app_dir" "$output"
