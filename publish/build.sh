#!/bin/sh
# The source, built in Docker from a clean export of this working tree: only what git tracks or would track, so
# nothing left lying in a directory reaches a package. Agents may be named; with none, every one is built. The
# browser's Chromium is made first, for each CPU architecture on that architecture (arm64 under emulation), in the
# sandbox's base itself, in a volume the build reads.
#
#   publish/build.sh [agent ...]
#
# In Git Bash on Windows, set MSYS_NO_PATHCONV=1 first.
set -e
cd "$(dirname "$0")/.."
# python:3.14-slim, the image of the sandbox's base python-3.14 (index sha256:f57c4c23…0a604), by each CPU
# architecture's own manifest digest in that index: Docker keeps one image per digest, so the index's digest can't
# hold both architectures at once.
X86_64=python:3.14-slim@sha256:080b4f1282edb604b21e61dfca35d1d215ed6cd1c17de27ccfc34e6fadc4ee49
ARM64=python:3.14-slim@sha256:4106fd2b23bc61f5822ee27318c96fd6f1c0696c79ef0f5e2bcc9034bf159e59
export_dir=$(mktemp -d)
trap 'rm -rf "$export_dir"' EXIT
git ls-files -co --exclude-standard -z -- . ':!catalog' | tar --null --ignore-failed-read -T - -cf - 2>/dev/null | tar -xf - -C "$export_dir"
here=$(pwd -W 2>/dev/null || pwd)
there=$(cd "$export_dir" && (pwd -W 2>/dev/null || pwd))
if [ $# -eq 0 ] || echo " $* " | grep -q " browser "; then
    docker run --rm --platform linux/amd64 -v "$there:/src:ro" -v agents-carried:/carried "$X86_64" sh -c \
        'rm -rf /carried/browser/x86_64 && sh /src/publish/chromium.sh /carried/browser/x86_64'
    docker run --rm --platform linux/arm64 -v "$there:/src:ro" -v agents-carried:/carried "$ARM64" sh -c \
        'rm -rf /carried/browser/arm64 && sh /src/publish/chromium.sh /carried/browser/arm64'
fi
# Wheels fetched once are kept in a volume of their own, so building again downloads only what is new.
docker run --rm --platform linux/amd64 -v "$there:/src:ro" -v agents-carried:/carried:ro -v "$here/catalog:/out" \
    -v decentai-agents-pip-cache:/root/.cache/pip "$X86_64" sh -c \
    "cd /src && python -m publish.build --out /out --carried /carried $*"
