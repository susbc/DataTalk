#!/usr/bin/env bash
set -euo pipefail

project_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
python_root=${1:?Pass a directory for the pinned build Python.}
arch=$(uname -m)
case "$arch" in
    x86_64) sha=ed82eead6b80ced86c75b6c7ecaa204e2dc4cb5b780eea0475f68414595afe55 ;;
    aarch64) sha=e1ce94941e27f99e4cdbabdfe5e82d05a35b76afbae977b8531d4afcd35b2566 ;;
    *) echo "Unsupported Linux build architecture: $arch" >&2; exit 1 ;;
esac

mkdir -p "$python_root" "$project_root/build" "$project_root/dist"
python_root=$(cd -- "$python_root" && pwd)
archive="$python_root/python.tar.gz"
curl --fail --silent --show-error --location --retry 3 --max-time 180 -o "$archive" \
    "https://github.com/astral-sh/python-build-standalone/releases/download/20261201/cpython-3.12.16%2B20261201-$arch-unknown-linux-gnu-install_only.tar.gz"
printf '%s  %s\n' "$sha" "$archive" | sha256sum --check
tar -xzf "$archive" -C "$python_root"

# Resolve wheels and freeze inside glibc 2.28 so the host runner's newer ABI
# does not affect wheel selection or the shared libraries copied by PyInstaller.
docker run --rm \
    --volume "$python_root/python:/opt/datatalk-python:ro" \
    --volume "$project_root:/work" --workdir /work \
    --env "DATATALK_BUILD_OWNER=$(id -u):$(id -g)" \
    "quay.io/pypa/manylinux_2_28_$arch" bash -euc '
        trap '\''chown -R "$DATATALK_BUILD_OWNER" build dist'\'' EXIT
        dnf -qy install libpq-devel
        /opt/datatalk-python/bin/python3.12 -m venv /tmp/datatalk-build-env
        build_python=/tmp/datatalk-build-env/bin/python
        CC=gcc "$build_python" -m pip install -r requirements.txt -r requirements-build.txt -c packaging/constraints.txt
        "$build_python" -m PyInstaller text2sql.spec --noconfirm
    '
