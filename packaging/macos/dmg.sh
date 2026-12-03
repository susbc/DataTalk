#!/usr/bin/env bash
# macOS 安装包制作：PyInstaller .app → .dmg（打包 spec §5.5）。
#
# 输入：dist/text2sql-agent.app（先 `.venv/bin/python -m PyInstaller text2sql.spec
#       --noconfirm` 构建；BUNDLE 名见 text2sql.spec）。
# 输出：dist/text2sql-agent-<version>-macos-{arm64,x64}.dmg（Applications 拖拽安装布局，
#       卷内含 README_FIRST_RUN.txt 首跑说明）。
#
# 依赖：create-dmg ≥ 1.3.0（brew install create-dmg；1.3.0 起 --add-file 为
#       四参形式 <卷内名> <源文件> <x> <y>）。仅可在 macOS 上运行。
# 用法（仓库根或任意目录均可）：
#   bash packaging/macos/dmg.sh              # 版本默认 1.0.0
#   bash packaging/macos/dmg.sh 1.2.3        # 位置参数指定版本
#   VERSION=1.2.3 bash packaging/macos/dmg.sh
# 版本优先级：位置参数 > VERSION 环境变量 > 仓库根 VERSION 文件（若有）> 1.0.0。
# CI（Task 6，macos-latest arm64）：brew install create-dmg 后直接调用本脚本。
#
# 注意：v1 不签名/不公证，用户首次打开需右键→打开绕过 Gatekeeper
# （详见 packaging/README_FIRST_RUN.txt）。文件名由 .app 的实际架构决定。
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

# --- 版本解析：位置参数 > 环境变量 > VERSION 文件 > 默认 1.0.0 ---
VERSION="${1:-${VERSION:-}}"
if [[ -z "$VERSION" && -f "$PROJECT_ROOT/VERSION" ]]; then
    VERSION="$(tr -d '[:space:]' < "$PROJECT_ROOT/VERSION")"
fi
VERSION="${VERSION:-1.0.0}"

APP_NAME="text2sql-agent.app"
APP_PATH="$PROJECT_ROOT/dist/$APP_NAME"
README_PATH="$SCRIPT_DIR/../README_FIRST_RUN.txt"

# --- 前置检查（缺工具/缺产物时给出可操作的错误信息）---
if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "错误：dmg 只能在 macOS 上制作（当前：$(uname -s)）。" >&2
    exit 1
fi
if [[ ${CI:-} != true ]] && ! command -v create-dmg >/dev/null 2>&1; then
    echo "错误：未找到 create-dmg。请先安装：brew install create-dmg" >&2
    exit 1
fi
if [[ ! -d "$APP_PATH" ]]; then
    echo "错误：未找到 $APP_PATH" >&2
    echo "请先构建：.venv/bin/python -m PyInstaller text2sql.spec --noconfirm" >&2
    exit 1
fi
if [[ ! -f "$README_PATH" ]]; then
    echo "错误：未找到首跑说明 $README_PATH" >&2
    exit 1
fi

APP_ARCH=$(lipo -archs "$APP_PATH/Contents/MacOS/text2sql-agent")
case "$APP_ARCH" in
    arm64) INSTALLER_ARCH=arm64 ;;
    x86_64) INSTALLER_ARCH=x64 ;;
    *) echo "不支持的 .app 架构：$APP_ARCH" >&2; exit 1 ;;
esac
DMG_PATH="$PROJECT_ROOT/dist/text2sql-agent-${VERSION}-macos-$INSTALLER_ARCH.dmg"
PKG_PATH="$PROJECT_ROOT/dist/text2sql-agent-${VERSION}-macos-$INSTALLER_ARCH.pkg"

# create-dmg 拒绝覆盖已存在的输出文件，先清理旧产物与失败残留的读写中间镜像。
rm -f "$DMG_PATH" "$PROJECT_ROOT/dist/"rw.*.text2sql-agent-*.dmg

installer_work=$(mktemp -d)
trap 'rm -rf -- "$installer_work"' EXIT
package_root="$installer_work/root"
components="$installer_work/components.plist"
component_pkg="$installer_work/datatalk.pkg"
mkdir -p "$package_root"
ditto "$APP_PATH" "$package_root/$APP_NAME"
pkgbuild --analyze --root "$package_root" "$components"
# Installer must use /Applications even when LaunchServices already knows a
# copy on a mounted DMG or in the project's build directory.
test "$(/usr/libexec/PlistBuddy -c 'Print :0:RootRelativeBundlePath' "$components")" = "$APP_NAME"
/usr/libexec/PlistBuddy -c 'Set :0:BundleIsRelocatable false' "$components"
pkgbuild --root "$package_root" --component-plist "$components" --install-location /Applications \
    --identifier com.susuan.text2sql-agent --version "$VERSION" "$component_pkg"
productbuild --package "$component_pkg" "$PKG_PATH"
echo "完成：${PKG_PATH}（$(du -h "$PKG_PATH" | cut -f1)）"

echo "制作 dmg：$APP_NAME → ${DMG_PATH}（版本 ${VERSION}）"
# 布局：左侧 .app 图标，右侧 Applications 拖拽链接，底部居中首跑说明。
# --no-internet-enable：跳过已废弃的 internet-enable 标记步骤。
# --format UDZO：zlib 压缩（兼容性与速度均衡；约 550MB 包体压缩后显著缩小）。
CREATE_DMG_ARGS=(
    --volname "text2sql-agent $VERSION"
    --window-size 660 420
    --icon-size 96
    --icon "$APP_NAME" 165 180
    --app-drop-link 495 180
    --add-file "README_FIRST_RUN.txt" "$README_PATH" 330 330
    --no-internet-enable
    --format UDZO
)
if [[ ${CI:-} == true ]]; then
    # Build the disk image without attaching a writable disk or opening Finder.
    ln -s /Applications "$package_root/Applications"
    cp "$README_PATH" "$package_root/README_FIRST_RUN.txt"
    hdiutil create -fs APFS -format UDZO -volname "text2sql-agent $VERSION" \
        -srcfolder "$package_root" "$DMG_PATH"
elif ! create-dmg "${CREATE_DMG_ARGS[@]}" "$DMG_PATH" "$APP_PATH"; then
    # Finder 美化 AppleScript 偶发超时（-1712），无 GUI/CI 环境尤甚。
    # 回退 --skip-jenkins：跳过图标位置/窗口尺寸美化，Applications 拖拽
    # 链接与卷内容（.app + README）不变，安装功能不受影响。
    echo "警告：create-dmg 完整布局失败（多为 Finder AppleScript 超时 -1712）。" >&2
    echo "      以 --skip-jenkins 重试：跳过 Finder 美化，卷内容与拖拽安装不变。" >&2
    rm -f "$DMG_PATH" "$PROJECT_ROOT/dist/"rw.*.text2sql-agent-*.dmg
    create-dmg --skip-jenkins "${CREATE_DMG_ARGS[@]}" "$DMG_PATH" "$APP_PATH"
fi

if [[ ! -f "$DMG_PATH" ]]; then
    echo "错误：create-dmg 未产出 $DMG_PATH" >&2
    exit 1
fi
echo "完成：${DMG_PATH}（$(du -h "$DMG_PATH" | cut -f1)）"
