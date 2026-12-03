#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

if [[ "$1" == prepare ]]; then
    mkdir -p publication
    version=$(tr -d '[:space:]' < VERSION)
    tag=${MIRROR_TAG:-v$version}
    [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]

    if [[ -n "${MIRROR_TAG:-}" ]]; then
        gh release view "$tag" --json isDraft,isPrerelease --jq 'select(.isDraft or .isPrerelease)' > publication/unpublished.json
        test ! -s publication/unpublished.json
        gh release download "$tag" --dir publication \
            --pattern '*.dmg' --pattern '*.pkg' --pattern '*-setup.exe' --pattern '*.deb' --pattern '*.AppImage'
    else
        expected=(
            "text2sql-agent-$version-windows-x64-setup.exe"
            "text2sql-agent-$version-macos-arm64.dmg" "text2sql-agent-$version-macos-arm64.pkg"
            "text2sql-agent-$version-macos-x64.dmg" "text2sql-agent-$version-macos-x64.pkg"
            "text2sql-agent-$version-linux-amd64.deb" "text2sql-agent-$version-linux-arm64.deb"
            "text2sql-agent-$version-linux-x86_64.AppImage" "text2sql-agent-$version-linux-aarch64.AppImage"
        )
        for installer in "${expected[@]}"; do
            install -m 0644 "artifacts/$installer" "publication/$installer"
        done
    fi
    printf '%s\n' "$tag" > publication/tag
    (
        cd publication
        files=(*.dmg *.pkg *-setup.exe *.deb *.AppImage)
        test "${#files[@]}" -gt 0
        sha256sum -- "${files[@]}" > SHA256SUMS
    )

    if [[ -z "${MIRROR_TAG:-}" ]]; then
        if [[ "$GITHUB_REF_TYPE" == branch ]]; then
            git -c user.name='github-actions[bot]' -c user.email='41898282+github-actions[bot]@users.noreply.github.com' \
                tag -a "$tag" -m "DataTalk $tag" "$GITHUB_SHA"
            git push origin "refs/tags/$tag"
        fi
        notes="docs/release-notes/$tag.md"
        note_args=(--generate-notes)
        if [[ -f "$notes" ]]; then note_args=(--notes-file "$notes"); fi
        gh release create "$tag" publication/SHA256SUMS publication/*.dmg publication/*.pkg \
            publication/*-setup.exe publication/*.deb publication/*.AppImage \
            --verify-tag --title "数语 DataTalk $tag" "${note_args[@]}"
    fi
elif [[ "$1" == mirror ]]; then
    cd publication
    tag=$(<tag)
    registry="ghcr.io/${GITHUB_REPOSITORY,,}-installers:$tag"
    files=(*.dmg *.pkg *-setup.exe *.deb *.AppImage)
    blobs=(SHA256SUMS:text/plain)
    for file in "${files[@]}"; do blobs+=("$file:application/octet-stream"); done

    printf '%s' "$GH_TOKEN" | oras login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
    oras push "$registry" --artifact-type application/vnd.datatalk.installers.v1 \
        --annotation "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
        --annotation "org.opencontainers.image.version=$tag" "${blobs[@]}"
    oras manifest fetch "$registry" > manifest.json
    for file in "${files[@]}" SHA256SUMS; do
        digest=$(sha256sum -- "$file")
        jq -e --arg name "$file" --arg digest "sha256:${digest%% *}" \
            'any(.layers[]; .annotations["org.opencontainers.image.title"] == $name and .digest == $digest)' \
            manifest.json > /dev/null
    done
else
    echo 'Usage: publish-installers.sh prepare|mirror' >&2
    exit 2
fi
