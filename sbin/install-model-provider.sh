#!/bin/sh
#
# install-model-provider.sh — root-side install for sbin/model-provider
# (CQ·667 slice 1, E34).
#
# Creates /opt/builder/libexec and /opt/builder/config (root-owned, 0755) and
# installs a root-owned copy of sbin/model-provider at
# /opt/builder/libexec/model-provider (root:wheel 0755) — NOT a symlink into
# the repo tree, the same reasoning sbin/install-sshd-watchdog.sh gives for
# its own daemon script: a root-run tool following a user-writable path is a
# privilege-escalation surface.
#
# Does NOT write /opt/builder/config/model-providers itself. That record is
# written only by `model-provider enable`/`disable`, under sudo, with the
# operator who ran it and the time — an install step writing it first would
# have no operator or time to record.
#
# Run once:  sudo sh sbin/install-model-provider.sh
#
# Idempotent — re-running re-copies the tool and re-asserts the directories'
# ownership and mode.

set -eu

REPO="$(cd "$(dirname "$0")/.." && pwd)"
LIBEXEC=/opt/builder/libexec
CONFIG=/opt/builder/config

if [ "$(id -u)" != "0" ]; then
  echo "must run as root: sudo sh sbin/install-model-provider.sh" >&2
  exit 2
fi

mkdir -p "$LIBEXEC" "$CONFIG"
chown root:wheel "$LIBEXEC" "$CONFIG"
chmod 755 "$LIBEXEC" "$CONFIG"

install -o root -g wheel -m 755 "$REPO/sbin/model-provider" "$LIBEXEC/model-provider"

echo "model-provider installed at $LIBEXEC/model-provider."
echo "Enable a provider with: sudo $LIBEXEC/model-provider enable <provider>"
