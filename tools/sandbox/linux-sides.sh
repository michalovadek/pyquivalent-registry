#!/usr/bin/env bash
# The runner job's sandbox on Linux: each side runs as its own
# unprivileged user, and after installation the sides' processes are killed and their
# outbound network is blocked.
#
#   sudo bash tools/sandbox/linux-sides.sh setup     users pyq-a and pyq-b, the work directory
#   sudo bash tools/sandbox/linux-sides.sh lockdown  kill pyq-* processes, block their network,
#                                                    let them write under out/raw only
#   sudo bash tools/sandbox/linux-sides.sh verify RUNNER_TEMP
#                                                    check, as each side user, what it cannot do
#   sudo bash tools/sandbox/linux-sides.sh stop      kill pyq-* processes (before the upload)
#   sudo bash tools/sandbox/linux-sides.sh teardown  undo setup and lockdown
#
# Who runs what. The runner user (SUDO_USER) runs the orchestrator (`pyquivalent run`). The
# engine starts each side's process as `sudo -n -u pyq-a -- env VAR=... exe ...` (only the
# variables the side needs are passed; sudo resets the rest, so no token reaches a side).
# That needs passwordless sudo from the runner user to the side users. GitHub-hosted runners
# already give the runner user passwordless sudo to everyone; setup also writes
# /etc/sudoers.d/pyq-sides, which grants exactly runner -> (pyq-a, pyq-b), so the script also
# works on a runner without the blanket rule. The side users themselves get no sudo, no
# login shell, no admin group (sudo, adm, docker, ...), no cron or at jobs, and a cap on
# their number of processes.
#
# Directories. The runner user runs its own tools with sudo rights, so they must not sit
# where a side can write. /srv/pyq belongs to the runner user and the group pyq
# (setgid, mode 2750): the sides can enter and read it but create, rename or delete nothing
# in it. The workflow keeps everything there at umask 0022: the tool environment and its
# Pythons (/srv/pyq/tools, which the sides must read: the harness and their interpreters
# live there), the environments (/srv/pyq/cache) and the engine's output (/srv/pyq/out).
# The runner's uv cache and the logs a job prints stay in RUNNER_TEMP, under the runner's
# home, which setup closes to other users. The one place the sides may write is under
# /srv/pyq/out/raw: lockdown gives it a default ACL (group pyq: rwx), which every directory
# the execute stage creates there inherits.
#
# That is not yet isolation: the orchestrator (the runner user) then writes and reads by
# name in directories the sides can write (code.py and job.json in each process's work
# directory, worker.log, execute.json, log tails), and follows links there. A side can plant
# a link in another process's directory that points at a file the runner owns, for example
# a .pth file in the tool environment, and the runner writes through it and later executes
# it. Only the engine can fix this; until then the registry records every run as
# shared-user (config.toml: sides_isolated = false).
#
# Network. lockdown inserts, for each side user and for IPv4 and IPv6, at the top of OUTPUT:
# loopback DNS (the systemd-resolved stub) refused, other loopback allowed (R's PSOCK
# clusters and similar local workers need it), everything else refused. It then checks
# with curl, as each side user, that the outside cannot be reached. Without iptables or
# ip6tables it stops with an error: a run must not claim isolation it does not have.
set -euo pipefail

SIDES=(pyq-a pyq-b)
GROUP=pyq
ROOT=/srv/pyq
TOOLS=$ROOT/tools
OUT_RAW=$ROOT/out/raw
SUDOERS=/etc/sudoers.d/pyq-sides
LIMITS=/etc/security/limits.d/pyq-sides.conf
NPROC=4096
PROBES=(https://pypi.org/simple/ https://1.1.1.1/)
PRIVILEGED_GROUPS=" root sudo admin wheel adm docker lxd libvirt kvm disk shadow systemd-journal "

# Run a command as a side user, quietly; its exit status is the command's.
as_side() {
  local user="$1"
  shift
  sudo -n -u "$user" -- "$@" >/dev/null 2>&1
}

# The command must fail as the side user: if it succeeds, the sandbox is broken.
must_fail() {
  local user="$1"
  shift
  if as_side "$user" "$@"; then
    die "$user could run: $* (the sandbox does not hold)"
  fi
}

die() {
  echo "linux-sides.sh: $*" >&2
  exit 1
}

need_root() {
  [ "$(id -u)" -eq 0 ] || die "run this as root (through sudo)"
}

runner_user() {
  local u="${SUDO_USER:-}"
  if [ -z "$u" ] || [ "$u" = root ]; then
    die "run this through sudo from the runner user"
  fi
  printf '%s' "$u"
}

kill_sides() {
  local u i
  for u in "${SIDES[@]}"; do
    id "$u" >/dev/null 2>&1 || continue
    for i in 1 2 3 4 5 6 7 8 9 10; do
      pkill -STOP -u "$u" >/dev/null 2>&1 || true
      pkill -KILL -u "$u" >/dev/null 2>&1 || true
      pgrep -u "$u" >/dev/null 2>&1 || break
      sleep 1
    done
    if pgrep -u "$u" >/dev/null 2>&1; then
      die "processes of $u survived $i rounds of SIGKILL"
    fi
  done
}

# Insert (-I) or delete (-D) one side user's rules. Each insert goes to the top, so the
# rules match in the reverse of this order: DNS stub refused, loopback allowed, the rest
# refused.
rules() {
  local tool="$1" op="$2" user="$3"
  local at=()
  if [ "$op" = "-I" ]; then
    at=(1)
  fi
  "$tool" "$op" OUTPUT "${at[@]}" -m owner --uid-owner "$user" -j REJECT
  "$tool" "$op" OUTPUT "${at[@]}" -m owner --uid-owner "$user" -o lo -j ACCEPT
  "$tool" "$op" OUTPUT "${at[@]}" -m owner --uid-owner "$user" -o lo -p udp --dport 53 -j REJECT
  "$tool" "$op" OUTPUT "${at[@]}" -m owner --uid-owner "$user" -o lo -p tcp --dport 53 -j REJECT
}

setup() {
  need_root
  local runner u g f tmp
  runner="$(runner_user)"
  getent group "$GROUP" >/dev/null || groupadd --system "$GROUP"
  for u in "${SIDES[@]}"; do
    if ! id "$u" >/dev/null 2>&1; then
      useradd --create-home --shell /usr/sbin/nologin --user-group --groups "$GROUP" "$u"
    fi
    for g in $(id -nG "$u"); do
      case "$PRIVILEGED_GROUPS" in
        *" $g "*) die "$u is in the privileged group $g" ;;
      esac
    done
    if grep -q "may run" < <(sudo -n -l -U "$u" 2>/dev/null || true); then
      die "$u may use sudo"
    fi
    chmod 0750 "$(getent passwd "$u" | cut -d: -f6)"
  done

  install -d -o "$runner" -g "$GROUP" -m 2750 "$ROOT"
  install -d -o "$runner" -g "$GROUP" -m 2755 "$TOOLS"
  # The runner's home holds RUNNER_TEMP (logs, the uv cache, the step files) and the
  # runner's own state: closed to the side users, who are "other" there.
  chmod o-rwx "$(getent passwd "$runner" | cut -d: -f6)"
  if ! command -v setfacl >/dev/null; then
    DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null &&
      DEBIAN_FRONTEND=noninteractive apt-get install -y -qq acl >/dev/null || true
  fi
  command -v setfacl >/dev/null || die "setfacl is missing (package acl)"

  tmp="$(mktemp)"
  printf '%s ALL=(%s) NOPASSWD: ALL\n' "$runner" "$(IFS=,; echo "${SIDES[*]}")" >"$tmp"
  visudo -cf "$tmp" >/dev/null || die "the sudoers rule does not parse"
  install -o root -g root -m 0440 "$tmp" "$SUDOERS"
  rm -f "$tmp"

  : >"$LIMITS"
  for u in "${SIDES[@]}"; do
    printf '%s hard nproc %s\n' "$u" "$NPROC" >>"$LIMITS"
    for f in /etc/cron.deny /etc/at.deny; do
      grep -qx "$u" "$f" 2>/dev/null || echo "$u" >>"$f"
    done
  done

  for u in "${SIDES[@]}"; do
    sudo -u "$runner" -- sudo -n -u "$u" -- true || die "$runner cannot start processes as $u"
  done
  echo "side users: pyq-a (uid $(id -u pyq-a)), pyq-b (uid $(id -u pyq-b)); work directory $ROOT"
}

verify_blocked() {
  local u url
  command -v curl >/dev/null || die "curl is missing, so the network block cannot be checked"
  for u in "${SIDES[@]}"; do
    for url in "${PROBES[@]}"; do
      if sudo -n -u "$u" -- curl --silent --max-time 5 --output /dev/null "$url"; then
        die "$u can still reach $url: the network block does not work"
      fi
    done
  done
}

lockdown() {
  need_root
  local u tool
  kill_sides
  for tool in iptables ip6tables; do
    command -v "$tool" >/dev/null ||
      die "$tool is missing: the sides' network cannot be blocked, so the run stops here"
  done
  for u in "${SIDES[@]}"; do
    id "$u" >/dev/null 2>&1 || die "$u does not exist: run setup first"
    for tool in iptables ip6tables; do
      rules "$tool" -I "$u"
    done
  done
  verify_blocked
  kill_sides
  grant_outputs
  echo "processes of ${SIDES[*]} killed; their network is blocked; they may write under $OUT_RAW"
}

# Let the side users write what the execute stage creates under out/raw, and nothing else:
# a default ACL that new files and directories there inherit. raw/ itself and what the
# install stage wrote (run.json, envs.json, the logs) keep their runner-only modes.
grant_outputs() {
  local runner
  runner="$(runner_user)"
  if [ -L "$OUT_RAW" ] || [ ! -d "$OUT_RAW" ]; then
    die "$OUT_RAW is not a directory: run the install stage first"
  fi
  [ "$(stat -c %U "$OUT_RAW")" = "$runner" ] || die "$OUT_RAW does not belong to $runner"
  setfacl -m "default:group:${GROUP}:rwx,default:mask::rwx" "$OUT_RAW"
}

# Check, as each side user, that the sandbox holds: it cannot rename or replace the runner's
# tools, cannot enter the runner's home or RUNNER_TEMP, cannot write anywhere in the work
# directory except under out/raw (where it must be able to write), and can read the tools.
verify() {
  need_root
  local runner home temp u d probe
  runner="$(runner_user)"
  temp="${1:-}"
  if [ -z "$temp" ] || [ ! -d "$temp" ]; then
    die "usage: linux-sides.sh verify RUNNER_TEMP (an existing directory)"
  fi
  home="$(getent passwd "$runner" | cut -d: -f6)"
  [ -d "$TOOLS/venv" ] || die "no tool environment at $TOOLS/venv"
  cd /
  # hard links to files a side cannot write must be refused by the kernel
  [ "$(sysctl -n fs.protected_hardlinks)" = 1 ] || die "fs.protected_hardlinks is not 1"
  # Nothing under the root may be group- or world-writable, or carry an ACL, except under
  # out/raw. Symbolic links are skipped: their own mode is always 0777 and never used.
  local loose
  loose="$(find "$ROOT" -path "$OUT_RAW" -prune -o ! -type l -perm /022 -print)"
  [ -z "$loose" ] || die "writable by group or others outside $OUT_RAW: ${loose//$'\n'/ }"
  command -v getfacl >/dev/null || die "getfacl is missing (package acl)"
  loose="$(getfacl -R -P -s -p "$ROOT" 2>/dev/null | sed -n 's/^# file: //p' |
    grep -v -e "^${OUT_RAW}\$" -e "^${OUT_RAW}/" || true)"
  [ -z "$loose" ] || die "ACLs outside $OUT_RAW: ${loose//$'\n'/ }"
  probe="$OUT_RAW/.pyq-verify"
  sudo -u "$runner" -- mkdir -p "$probe" # made by the runner, as the execute stage does
  for u in "${SIDES[@]}"; do
    must_fail "$u" mv "$TOOLS/venv" "$TOOLS/venv.moved"
    must_fail "$u" mv "$TOOLS" "$ROOT/tools.moved"
    must_fail "$u" sh -c 'cd "$1"' sh "$home"
    must_fail "$u" sh -c 'cd "$1"' sh "$temp"
    for d in "$ROOT" "$TOOLS" "$TOOLS/venv" "$ROOT/cache" "$ROOT/submission" "$ROOT/out" \
      "$OUT_RAW"; do
      must_fail "$u" touch "$d/.pyq-probe"
    done
    must_fail "$u" sh -c 'printf x >> "$1"' sh "$OUT_RAW/run.json"
    as_side "$u" touch "$probe/$u" || die "$u cannot write under $OUT_RAW"
    as_side "$u" cat "$TOOLS/venv/pyvenv.cfg" || die "$u cannot read the tool environment"
  done
  rm -rf "$probe"
  echo "sandbox verified for ${SIDES[*]}"
}

stop() {
  need_root
  kill_sides
  echo "processes of ${SIDES[*]} killed"
}

teardown() {
  need_root
  local u tool f
  kill_sides
  for u in "${SIDES[@]}"; do
    id "$u" >/dev/null 2>&1 || continue
    for tool in iptables ip6tables; do
      command -v "$tool" >/dev/null || continue
      while rules "$tool" -D "$u" 2>/dev/null; do :; done
    done
    userdel --remove "$u" 2>/dev/null || true
    for f in /etc/cron.deny /etc/at.deny; do
      [ -f "$f" ] && sed -i "/^${u}\$/d" "$f"
    done
  done
  rm -f "$SUDOERS" "$LIMITS"
  rm -rf "$ROOT"
  if getent group "$GROUP" >/dev/null; then
    groupdel "$GROUP" || true
  fi
  echo "sandbox removed"
}

case "${1:-}" in
  setup) setup ;;
  lockdown) lockdown ;;
  verify) verify "${2:-}" ;;
  stop) stop ;;
  teardown) teardown ;;
  *) die "usage: linux-sides.sh setup|lockdown|verify RUNNER_TEMP|stop|teardown" ;;
esac
