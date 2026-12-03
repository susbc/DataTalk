#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
project_root=$(cd -- "$script_dir/../.." && pwd)
version=$(tr -d '[:space:]' < "$project_root/VERSION")
onedir="$project_root/dist/text2sql-agent"

if [[ $(uname -s) != Linux ]]; then
    echo 'Build the AppImage on Linux.' >&2
    exit 1
fi
arch=$(uname -m)
case "$arch" in
    x86_64)
        tool_sha=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
        runtime_sha=2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d
        ;;
    aarch64)
        tool_sha=f0837e7448a0c1e4e650a93bb3e85802546e60654ef287576f46c71c126a9158
        runtime_sha=00cbdfcf917cc6c0ff6d3347d59e0ca1f7f45a6df1a428a0d6d8a78664d87444
        ;;
    *)
        echo "Unsupported AppImage build architecture: $arch" >&2
        exit 1
        ;;
esac
output="$project_root/dist/text2sql-agent-$version-linux-$arch.AppImage"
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

tool="$build_dir/appimagetool-$arch.AppImage"
runtime="$build_dir/runtime-$arch"
curl --fail --silent --show-error --location --retry 3 -o "$tool" \
    "https://github.com/AppImage/appimagetool/releases/download/1.9.1/appimagetool-$arch.AppImage"
curl --fail --silent --show-error --location --retry 3 -o "$runtime" \
    "https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-$arch"
printf '%s  %s\n' "$tool_sha" "$tool" "$runtime_sha" "$runtime" | sha256sum --check
chmod +x "$tool"

APPIMAGE_EXTRACT_AND_RUN=1 ARCH="$arch" VERSION="$version" "$tool" \
    --no-appstream --runtime-file "$runtime" "$app_dir" "$output"
