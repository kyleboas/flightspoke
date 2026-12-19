#!/usr/bin/env bash
# Install hubscope as a service, plus hubscope-update.timer, which pulls the scope and hubscope checkouts every
# minute and restarts the site when either changed, so pushing to GitHub deploys. hubscope needs no secrets.
# Its routes download and aircraft sightings live in the state dir (/var/lib/hubscope, or ~/.local/state/hubscope).
#
#   sudo bash deploy/install-service.sh   # system service: its own throwaway user (DynamicUser), read-only checkouts
#   bash deploy/install-service.sh        # without root: systemd user units for the current user
#
# Installing the system service removes the user units.
set -euo pipefail
command -v systemctl >/dev/null || { echo "This installs the site's Linux server (systemd). Run it there (ssh coding)." >&2; exit 1; }

SITE="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${PORT:-8809}"
if [[ $EUID -eq 0 ]]; then
  AGENT_USER="${SUDO_USER:-kyle}"
  AGENT_HOME="$(getent passwd "$AGENT_USER" | cut -d: -f6)"
else
  AGENT_USER="$(id -un)"; AGENT_HOME="$HOME"
fi
SCOPE="${SCOPE:-$AGENT_HOME/scope}"
[[ -f "$SCOPE/scope/core.py" ]] || { echo "no scope checkout at $SCOPE (set SCOPE=...)" >&2; exit 1; }

# The updater: fetch, then fast-forward (not "git pull": the other sites' updaters fetch the shared scope checkout
# at the same moment), under the lock they use too. as_agent runs git as the checkouts' owner.
updater() {   # $1: how to run git as the agent user, $2: how to restart, $3: state dir
  cat <<SCRIPT
#!/usr/bin/env bash
set -uo pipefail
lock=/run/lock/scope-git.lock
{ exec 9>>"\$lock" || exec 9<"\$lock"; } 2>/dev/null && flock -w 50 9 || true
for repo in $SCOPE $SITE; do
  $1 git -C "\$repo" fetch -q origin || true
  $1 git -C "\$repo" merge --ff-only -q '@{u}' || echo "update failed in \$repo" >&2
done
exec 9>&-
# Only the parts of scope hubscope uses (the scope/ package and the map lines), so a change to another scope site's
# page doesn't restart this one (each restart is ~10-25 s of 502s, and scope often gets several merges in a row).
now="\$(git -C $SCOPE rev-parse HEAD:scope HEAD:web/geo/lines.json | tr '\\n' ' ')\$(git -C $SITE rev-parse HEAD)"
last="\$(cat $3/revs 2>/dev/null)"
if [[ "\$now" != "\$last" ]]; then
  $2 && echo "\$now" > $3/revs && echo "deployed \$now"
fi
SCRIPT
}
TIMER='[Unit]
Description=Check for hubscope updates every minute

[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
'

if [[ $EUID -eq 0 ]]; then
  # retire the user units, if they were installed first
  uid="$(id -u "$AGENT_USER")"
  if [[ -f "$AGENT_HOME/.config/systemd/user/hubscope.service" ]]; then
    sudo -u "$AGENT_USER" XDG_RUNTIME_DIR="/run/user/$uid" systemctl --user disable --now hubscope.service hubscope-update.timer || true
    rm -f "$AGENT_HOME"/.config/systemd/user/hubscope{.service,-update.service,-update.timer} "$AGENT_HOME/.local/lib/hubscope-update.sh"
    sudo -u "$AGENT_USER" XDG_RUNTIME_DIR="/run/user/$uid" systemctl --user daemon-reload || true
  fi
  cat > /etc/systemd/system/hubscope.service <<UNIT
[Unit]
Description=hubscope (hubscope.kyleboas.com)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
DynamicUser=true
EnvironmentFile=-/etc/hubscope.env
TimeoutStopSec=20
Environment=HUBSCOPE_STATE=/var/lib/hubscope
StateDirectory=hubscope
ProtectHome=tmpfs
BindReadOnlyPaths=$SCOPE $SITE
ExecStart=/usr/bin/python3 $SITE/server.py --scope $SCOPE --port $PORT --host 127.0.0.1
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
InaccessiblePaths=-/etc/agent-secrets
CapabilityBoundingSet=
RestrictSUIDSGID=true
LockPersonality=true
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
# The internet only: not the droplet's private network, the tailnet, or the cloud metadata service. Loopback stays
# open (cloudflared reaches the site there, and DNS is 127.0.0.53), so services on 127.0.0.1 must check who's asking.
IPAddressDeny=169.254.0.0/16 fe80::/10 224.0.0.0/4 ff00::/8 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 100.64.0.0/10 fc00::/7
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallFilter=~@privileged
SystemCallErrorNumber=EPERM
RestrictNamespaces=true
RestrictRealtime=true
ProtectHostname=true
ProtectProc=invisible
PrivateIPC=true
MemoryMax=400M

[Install]
WantedBy=multi-user.target
UNIT
  UPDATER=/usr/local/lib/hubscope-update.sh
  updater "runuser -u $AGENT_USER --" "systemctl restart hubscope.service" /var/lib/hubscope-update > "$UPDATER"
  chmod 0755 "$UPDATER"
  cat > /etc/systemd/system/hubscope-update.service <<UNIT
[Unit]
Description=Pull scope and hubscope from GitHub and restart hubscope when they change
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
Environment=GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0=*
StateDirectory=hubscope-update
ExecStart=$UPDATER
UNIT
  printf '%s\n[Install]\nWantedBy=timers.target\n' "$TIMER" > /etc/systemd/system/hubscope-update.timer
  chmod 0644 /etc/systemd/system/hubscope{.service,-update.service,-update.timer}
  systemctl daemon-reload
  systemctl enable hubscope.service >/dev/null
  systemctl enable --now hubscope-update.timer >/dev/null
  systemctl restart hubscope.service
  mkdir -p /var/lib/hubscope-update
  echo "$(git -c safe.directory='*' -C "$SCOPE" rev-parse HEAD) $(git -c safe.directory='*' -C "$SITE" rev-parse HEAD)" > /var/lib/hubscope-update/revs
  logs="journalctl -u hubscope -n 50"
else
  U="$HOME/.config/systemd/user"; STATE="$HOME/.local/state/hubscope-update"; UPDATER="$HOME/.local/lib/hubscope-update.sh"
  mkdir -p "$U" "$STATE" "$(dirname "$UPDATER")" "$HOME/.local/state/hubscope"
  cat > "$U/hubscope.service" <<UNIT
[Unit]
Description=hubscope (hubscope.kyleboas.com)
After=network-online.target

[Service]
Type=simple
Environment=HUBSCOPE_STATE=$HOME/.local/state/hubscope
ExecStart=/usr/bin/python3 $SITE/server.py --scope $SCOPE --port $PORT --host 127.0.0.1
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
MemoryMax=400M

[Install]
WantedBy=default.target
UNIT
  updater "" "systemctl --user restart hubscope.service" "$STATE" > "$UPDATER"
  chmod 0755 "$UPDATER"
  cat > "$U/hubscope-update.service" <<UNIT
[Unit]
Description=Pull scope and hubscope from GitHub and restart hubscope when they change

[Service]
Type=oneshot
ExecStart=$UPDATER
UNIT
  printf '%s\n[Install]\nWantedBy=timers.target\n' "$TIMER" > "$U/hubscope-update.timer"
  systemctl --user daemon-reload
  systemctl --user enable hubscope.service >/dev/null
  systemctl --user enable --now hubscope-update.timer >/dev/null
  systemctl --user restart hubscope.service
  echo "$(git -C "$SCOPE" rev-parse HEAD) $(git -C "$SITE" rev-parse HEAD)" > "$STATE/revs"
  logs="journalctl --user -u hubscope -n 50"
fi

for _ in $(seq 1 30); do
  curl -fsS -o /dev/null "http://127.0.0.1:$PORT/" 2>/dev/null && { echo "hubscope is up on $PORT"; exit 0; }
  sleep 1
done
echo "hubscope did not answer; see: $logs" >&2
exit 1
