#!/usr/bin/env bash
# Install rig (https://github.com/r-lib/rig), pinned by version and SHA-256, then the
# current R release. The runner job runs it as the runner user, before any submitted code.
#
# - The R installed here is the default R: PYQ_RSCRIPT names it for every side that wants
#   no other version, whatever else the runner image has.
# - PYQ_RIG_ADD=1 lets the engine's install stage add the R version a side wants (its own
#   `r`, or for a pinned side the R release current at its as-of date) with `rig add`. On
#   macOS the engine adds none.
# - rig asks for administrator rights itself: sudo on Linux and macOS; the Windows runner
#   user is an administrator.
#
# To update rig, change RIG_VERSION and the three digests below: the "digest" the GitHub
# API gives for each release asset (repos/r-lib/rig/releases/tags/v<version>), checked
# against sha256sum of the downloaded file. rig publishes no checksum files of its own.
set -euo pipefail

RIG_VERSION=0.12.0
base="https://github.com/r-lib/rig/releases/download/v$RIG_VERSION"

case "$RUNNER_OS/$RUNNER_ARCH" in
  Linux/X64)
    asset="rig-linux-x86_64-$RIG_VERSION.tar.gz"
    digest=c317e16cf926b853c58bd31debdab854a1e09de3c331d2fb1658e097d5470d67
    ;;
  macOS/ARM64)
    asset="rig-macos-arm64-$RIG_VERSION.tar.gz"
    digest=61c8cf78fd2a91f50f11a84ee9ce160100190764856db01adfa5ce3d94524e01
    ;;
  Windows/X64)
    asset="rig-windows-x86_64-$RIG_VERSION.zip"
    digest=a6a3c99d837f746316636213521aff5b61372dfd4f7e45c1fdebd16abc00d12d
    ;;
  *)
    echo "::error::no pinned rig build for $RUNNER_OS/$RUNNER_ARCH"
    exit 1
    ;;
esac

download="$RUNNER_TEMP/rig-download"
mkdir -p "$download"
curl -fsSL --retry 3 -o "$download/$asset" "$base/$asset"
if command -v sha256sum > /dev/null; then
  echo "$digest  $download/$asset" | sha256sum -c -
else
  echo "$digest  $download/$asset" | shasum -a 256 -c -
fi

if [ "$RUNNER_OS" = "Windows" ]; then
  # rig.exe with gsudo.exe and rig-shim.exe, which it calls; kept out of the work directory
  dest="$RUNNER_TEMP/rig"
  mkdir -p "$dest"
  # Git Bash on the Windows image has no unzip; Windows' own tar (bsdtar) reads zip files.
  "$(cygpath -u "$SYSTEMROOT")/System32/tar.exe" -xf "$(cygpath -w "$download/$asset")" \
    -C "$(cygpath -w "$dest")"
  bin="$dest/bin"
  cygpath -w "$bin" >> "$GITHUB_PATH"
else
  # Only bin/rig: rig then uses the system's CA certificates instead of share/rig/cacert.pem.
  # Extracted by root, so owned by root (the archive records its builder's uid).
  bin=/usr/local/bin
  sudo mkdir -p "$bin"
  sudo tar --no-same-owner -xzf "$download/$asset" -C /usr/local bin/rig
  echo "$bin" >> "$GITHUB_PATH"
fi
rig="$bin/rig"
"$rig" --version

# The default R: the one `rig add release` reports (as JSON on stdout), made the default
# whatever R the image already has. The engine bootstraps its own pak and names its own
# repositories.
added=$("$rig" add release --without-pak --without-repos --json)
name=$(jq -r .name <<< "$added")
version=$(jq -r .version <<< "$added")
binary=$(jq -r .binary <<< "$added")
"$rig" default "$name"
if [ "$RUNNER_OS" = "Windows" ]; then
  "$rig" add rtools # packages from GitHub may need compiling
fi

# Its Rscript sits next to its R binary. On macOS an Rscript starts R.framework's current
# R unless RHOME names its own (the engine sets RHOME the same way, envs/r_env.py rhome_for).
rscript="$(dirname "$binary")/Rscript"
if [ "$RUNNER_OS" = "Windows" ]; then
  rscript="$rscript.exe"
fi
if [ ! -f "$rscript" ]; then
  echo "::error::rig installed R $version, but there is no Rscript at $rscript"
  exit 1
fi
if [ "$RUNNER_OS" = "macOS" ]; then
  RHOME="$(dirname "$(dirname "$rscript")")"
  export RHOME
fi
runs=$("$rscript" -e 'cat(format(getRversion()))')
if [ "$runs" != "$version" ]; then
  echo "::error::rig installed R $version, but its Rscript runs R $runs"
  exit 1
fi
{
  echo "PYQ_RSCRIPT=$rscript"
  echo "PYQ_RIG_ADD=1"
} >> "$GITHUB_ENV"
