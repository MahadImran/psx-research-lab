#!/bin/bash
# Installs explicit opt-in controls only. Does not start any worker,
# create a launch agent, alter credentials, or modify the checked-out repo.
set -euo pipefail
umask 077
PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
if [[ "$(uname -s)" != Darwin ]]; then
  echo "This installer targets macOS. Nothing installed." >&2; exit 1
fi
repo="${1:-$HOME/work/PSX_RESEARCH_LAB}"
repo="$(cd "$repo" && git rev-parse --show-toplevel)"
origin="$(git -C "$repo" remote get-url origin)"
case "$origin" in
  https://github.com/MahadImran/psx-research-lab|https://github.com/MahadImran/psx-research-lab.git|git@github.com:MahadImran/psx-research-lab.git|git@github.com:MahadImran/psx-research-lab) ;;
  *) echo "Unexpected origin. Use the authorized PSX Research Lab clone." >&2; exit 1 ;;
esac
command -v python3 >/dev/null || { echo "Python 3 is required."; exit 1; }
git -C "$repo" fetch origin main
commit="$(git -C "$repo" rev-parse origin/main)"
base="$HOME/PSX-AutoDev/overnight"
controls="$HOME/PSX-AutoDev/AutoDev Controls"
mkdir -p "$base/releases" "$controls"
chmod 700 "$base" "$base/releases" "$controls"
release="$base/releases/$commit"
if [[ ! -d "$release" ]]; then
  stage="$(mktemp -d "$base/releases/.stage.XXXXXXXX")"
  trap 'rm -rf "$stage"' EXIT
  for name in autodev_overnight.py autodev_quota.py autodev_coord.py autodev_profile.json; do
    git -C "$repo" show "$commit:scripts/$name" > "$stage/$name"
  done
  python3 -m py_compile "$stage/autodev_overnight.py" "$stage/autodev_quota.py" "$stage/autodev_coord.py"
  mv "$stage" "$release"
  trap - EXIT
fi
# Bash-quote paths to support the owner's path and spaces in user-selected paths.
write_control() {
  local filename="$1" action="$2" providers="${3:-codex,antigravity}" duration="${4:-until-stopped}" temp
  temp="$(mktemp "$controls/.control.XXXXXXXX")"
  {
    printf '#!/bin/bash\nset -euo pipefail\numask 077\n'
    printf 'export PATH=%q:"$PATH"\n' "$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    printf 'runner=%q\nstate=%q\nrepo=%q\n' "$release/autodev_overnight.py" "$base" "$repo"
    if [[ "$action" == start ]]; then
      printf 'providers=%q\nduration=%q\n' "$providers" "$duration"
      cat <<'START'
echo "Unattended AutoDev (off until you start). Starting confirms manual coding sessions are idle. Codex uses the saved account-bound billing confirmation. Antigravity stays on included quota."
echo "Keep the Mac plugged in and lid open. Minimize this Terminal. Stop All.command requests a cooperative checkpoint; do not quit Terminal while a worker is active."
if [[ "$duration" == until-stopped ]]; then
  args=(--until-stopped)
else
  args=(--hours "$duration")
fi
exec /usr/bin/caffeinate -i python3 "$runner" start --repo "$repo" --state-dir "$state" --providers "$providers" "${args[@]}" --manual-sessions-stopped --billing-safeguards-confirmed
START
    else
      printf 'exec python3 "$runner" %s --state-dir "$state"\n' "$action"
    fi
  } > "$temp"
  chmod 700 "$temp"
  mv -f "$temp" "$controls/$filename"
}
write_control "Start AutoDev.command" start codex,antigravity until-stopped
write_control "Start AutoDev - 8 Hours.command" start codex,antigravity 8
write_control "Start Codex Only.command" start codex until-stopped
write_control "Start Antigravity Only.command" start antigravity until-stopped
write_control "View Status.command" status
write_control "Stop All.command" stop
echo "Installed (OFF): $controls"
echo "No agents started. Double-click a Start control only when you want to run."
echo "Version: $commit"
