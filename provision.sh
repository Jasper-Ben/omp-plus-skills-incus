#!/bin/bash
# Guest provisioning for the OMP development VM (Incus).
# Runs as root inside the guest via:
#   incus exec -T --cwd /root <vm> -- /bin/bash /usr/local/lib/omp-vm/provision.sh <guest-project-path>
# No Incus/host concepts beyond the fixed guest mount contract.
set -euo pipefail

BUN_VERSION='v1.4.4'
OMP_VERSION='v18.12.6'
SKILLS_VERSION='v1.3.1'

fail() { echo "provision: $*" >&2; exit 1; }

if [ "$(id -u)" -ne 0 ]; then fail "must run as root"; fi
if [ "$#" -ne 1 ]; then fail "usage: provision.sh <guest-project-path>"; fi
PROJECT_PATH="$1"
rm -f /usr/local/lib/omp-vm/.provision-ok
case "$PROJECT_PATH" in
  /home/dev/*) ;;
  *) fail "unexpected project path: $PROJECT_PATH" ;;
esac
OMP_PATH=/home/dev/.omp
cd /root

if getent group dev >/dev/null; then
  gid=$(getent group dev | cut -d: -f3)
  [ "$gid" = "1000" ] || fail "group 'dev' exists with GID $gid, expected 1000"
else
  if getent group 1000 >/dev/null; then
    other=$(getent group 1000 | cut -d: -f1)
    fail "GID 1000 is already used by group '$other'; reconcile deliberately"
  fi
  groupadd -g 1000 dev
fi

if id dev >/dev/null 2>&1; then
  uid=$(id -u dev)
  euid=$(id -g dev)
  home=$(getent passwd dev | cut -d: -f6)
  shell=$(getent passwd dev | cut -d: -f7)
  { [ "$uid" = "1000" ] && [ "$euid" = "1000" ] && [ "$home" = "/home/dev" ] \
    && [ "$shell" = "/bin/bash" ]; } \
    || fail "user 'dev' exists with unexpected identity (uid=$uid gid=$euid home=$home shell=$shell)"
else
  useradd -M -u 1000 -g 1000 -d /home/dev -s /bin/bash dev
fi
# The Incus agent may already have created /home/dev to mount shares;
# chown the directory itself only, never recursively into the shares.
mkdir -p /home/dev
chown dev:dev /home/dev
for f in .bashrc .profile .bash_logout; do
  if [ ! -e "/home/dev/$f" ] && [ -e "/etc/skel/$f" ]; then
    cp -a "/etc/skel/$f" "/home/dev/$f"
    chown dev:dev "/home/dev/$f"
  fi
done

# ---------------------------------------------------------------- 2. packages
apt-get update -y
DEBIAN_FRONTEND=noninteractive apt-get install -y -- \
  git \
  curl \
  direnv \
  xauth \
  x11-apps \
  dbus-user-session \
  fonts-dejavu-core \
  bash-completion \
  chromium \
  podman \
  podman-compose \
  unzip \
  tmux \
  vim \
  ca-certificates \
  sudo \
  openssh-server \
  netcat-openbsd \
  uidmap \
  slirp4netns \
  fuse-overlayfs

# ---------------------------------------------------------------- 3. sudoers
install -m 0440 /dev/null /etc/sudoers.d/90-omp-vm
echo 'dev ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/90-omp-vm
chown root:root /etc/sudoers.d/90-omp-vm
chmod 0440 /etc/sudoers.d/90-omp-vm
visudo -cf /etc/sudoers.d/90-omp-vm

# ---------------------------------------------------------------- 4. subuid/subgid
require_subids() {
  # $1 = /etc/subuid or /etc/subgid
  local file=$1 total=0 cur=100000
  local entries=() name range start count
  if [ -f "$file" ]; then
    while IFS= read -r line; do
      [ -z "$line" ] && continue
      case "$line" in \#*) continue ;; esac
      name=${line%%:*}
      range=${line#*:}
      start=${range%%:*}
      count=${range##*:}
      case "$start$count" in *[!0-9]*) fail "malformed line in $file: $line" ;; esac
      entries+=("$name $start $count")
      if [ "$name" = dev ]; then total=$((total + count)); fi
    done < "$file"
  fi
  if [ "$total" -ge 65536 ]; then return 0; fi
  while :; do
    local clash=0 e e_start e_end
    for e in "${entries[@]:-}"; do
      [ -z "$e" ] && continue
      e_start=$(echo "$e" | cut -d' ' -f2)
      e_count=$(echo "$e" | cut -d' ' -f3)
      e_end=$((e_start + e_count - 1))
      if [ "$cur" -le "$e_end" ] && [ "$e_start" -le "$((cur + 65535))" ]; then
        clash=1
        cur=$((e_end + 1))
      fi
    done
    [ "$clash" -eq 0 ] && break
  done
  echo "dev:$cur:65536" >> "$file"
}
require_subids /etc/subuid
require_subids /etc/subgid

# ---------------------------------------------------------------- 5. mounts
# Both shares must be real virtiofs mounts before any state is written;
# verify as the mapped development user, not root (root is unmapped).
for share_path in "$PROJECT_PATH" "$OMP_PATH"; do
  line=$(findmnt -nP -o TARGET -T "$share_path")
  target=${line#TARGET=}; target=${target#\"}; target=${target%\"}
  [ "$target" = "$share_path" ] \
    || fail "$share_path is not a distinct mount point"
  fstype=$(findmnt -nP -o FSTYPE -T "$share_path")
  fstype=${fstype#FSTYPE=}
  [ "${fstype#\"}" = 'virtiofs"' ] || fail "$share_path is not virtiofs-backed"
done
sudo -u dev test -r "$PROJECT_PATH" -a -w "$PROJECT_PATH" \
  || fail "user dev cannot read/write $PROJECT_PATH (check the uid/gid mapping)"
sudo -u dev test -r "$OMP_PATH" -a -w "$OMP_PATH" \
  || fail "user dev cannot read/write $OMP_PATH (check the uid/gid mapping)"

# ---------------------------------------------------------------- 6. services/hooks
loginctl enable-linger dev
RUNUID=$(id -u dev)
runas() { sudo -u dev env -i HOME=/home/dev \
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin "$@"; }
su - dev -c "XDG_RUNTIME_DIR=/run/user/$RUNUID systemctl --user daemon-reload \
  && XDG_RUNTIME_DIR=/run/user/$RUNUID systemctl --user start dbus.socket"
su - dev -c "XDG_RUNTIME_DIR=/run/user/$RUNUID systemctl --user enable --now podman.socket"

DIRENV_SHELLHOOK='eval "$(direnv hook bash)"'
DOCKER_HOST_LINE="export DOCKER_HOST=\"unix:///run/user/$RUNUID/podman/podman.sock\""
BASHRC_PATH=/home/dev/.bashrc
grep -qxF "$DIRENV_SHELLHOOK" "$BASHRC_PATH" || echo "$DIRENV_SHELLHOOK" >> "$BASHRC_PATH"
grep -qxF "$DOCKER_HOST_LINE" "$BASHRC_PATH" || echo "$DOCKER_HOST_LINE" >> "$BASHRC_PATH"
chown dev:dev "$BASHRC_PATH"
TMUX_SHELLHOOK='# Auto-attach tmux on SSH login; exiting tmux ends the SSH session
if [[ $- == *i* ]] && [[ -z "$TMUX" ]] && [[ -n "$SSH_TTY" ]] && command -v tmux >/dev/null 2>&1; then
  exec tmux new-session -A -s main
fi'
grep -qF 'exec tmux new-session' "$BASHRC_PATH" || printf '%s\n' "$TMUX_SHELLHOOK" >> "$BASHRC_PATH"
# tmux panes run login shells: /etc/profile resets PATH, then nix-daemon.sh's
# per-shell guard (inherited from the server's environment) stops it re-adding
# the nix dirs. Unset the guard so every pane's login shell gets nix on PATH.
TMUX_NIX_GUARD='set-environment -g -u __ETC_PROFILE_NIX_SOURCED'
TMUX_CONF_PATH=/home/dev/.tmux.conf
touch "$TMUX_CONF_PATH"
grep -qxF "$TMUX_NIX_GUARD" "$TMUX_CONF_PATH" || echo "$TMUX_NIX_GUARD" >> "$TMUX_CONF_PATH"
# Pane shells keep the DISPLAY of the attach that created them: after
# `./vm ssh -X` re-attaches, old panes still see no (or stale) DISPLAY and
# X11 apps fail with "Missing X server or $DISPLAY". Every tmux attach
# refreshes the *session* environment from the attached client
# (update-environment lists DISPLAY, and a client without DISPLAY clears
# it), so resync panes from the session environment at startup and before
# each prompt.
TMUX_X11_SYNC='# Resync DISPLAY from the most recent tmux attach (X11 forwarding).
# This also overwrites a DISPLAY set by hand inside a pane.
_sync_tmux_display() {
  local tmux_display
  tmux_display=$(tmux show-environment DISPLAY 2>/dev/null) || tmux_display=
  case $tmux_display in
    DISPLAY=*)
      [[ $DISPLAY != "${tmux_display#DISPLAY=}" ]] && export "$tmux_display"
      ;;
    *)
      unset DISPLAY
      ;;
  esac
}
if [[ -n "$TMUX" ]]; then
  _sync_tmux_display
  PROMPT_COMMAND="_sync_tmux_display${PROMPT_COMMAND:+; $PROMPT_COMMAND}"
fi'
grep -qF '_sync_tmux_display' "$BASHRC_PATH" || printf '%s\n' "$TMUX_X11_SYNC" >> "$BASHRC_PATH"
chown dev:dev "$BASHRC_PATH"
chown dev:dev "$TMUX_CONF_PATH"

# ------------------------------------------------------- 7. bun / omp / skills

if ! [ -x /home/dev/.bun/bin/bun ] \
   || [ "$(/home/dev/.bun/bin/bun --version 2>/dev/null || true)" != "${BUN_VERSION#v}" ]; then
  runas bash -c 'curl -fsSL https://bun.com/install | bash -s "bun-'"$BUN_VERSION"'"'
fi
runas bash -c '$HOME/.bun/bin/bun install -g @oh-my-pi/pi-coding-agent@'"$OMP_VERSION"
runas bash -c '$HOME/.bun/bin/bun install -g github:mattpocock/skills#'"$SKILLS_VERSION"
runas bash -c 'cd "$HOME" && mkdir -p "$HOME/.omp/agent/skills"
find "$HOME/.bun/install/global/node_modules/mattpocock-skills/skills" -name SKILL.md -type f |
while IFS= read -r skill; do
    dir="$(dirname "$skill")"
    name="$(basename "$dir")"
    ln -sfn "$dir" "$HOME/.omp/agent/skills/$name"
done'

# Bun installs its PATH hook into .bashrc (interactive shells only); expose
# the global bin dir to login shells too so noninteractive `bash -lc` checks
# and the $HOME/.bun/bin/omp shim can resolve bun.
BUN_PROFILE_LINE='export PATH="$HOME/.bun/bin:$PATH"'
PROFILE_PATH=/home/dev/.profile
grep -qxF "$BUN_PROFILE_LINE" "$PROFILE_PATH" || echo "$BUN_PROFILE_LINE" >> "$PROFILE_PATH"
chown dev:dev "$PROFILE_PATH"

# ------------------------------------------- 7b. SQLite WAL on virtiofs share
# SQLite WAL databases cannot live on the virtiofs share: WAL shared memory
# needs shared file mmap, which virtiofsd cannot provide. Bind-mount every
# *.db in the shared agent directory onto guest-local storage so -wal/-shm
# files live on the VM disk. Config, skills links, and session files stay
# shared. The mapping script is re-run at boot and whenever agent.db files
# appear (systemd path unit).
cat > /usr/local/lib/omp-vm/map-shared-dbs.sh <<'MAPDB'
#!/bin/bash
set -euo pipefail
AGENT_DIR=/home/dev/.omp/agent
DB_STATE=/home/dev/.omp-vm-state
fstype=$(findmnt -nP -o FSTYPE -T "$AGENT_DIR")
fstype=${fstype#FSTYPE=}
[ "${fstype#\"}" = 'virtiofs"' ] || { echo "map-shared-dbs: $AGENT_DIR is not on the virtiofs share yet" >&2; exit 1; }
mkdir -p "$AGENT_DIR" "$DB_STATE"
chown dev:dev "$DB_STATE"
chmod 0700 "$DB_STATE"
# SQLite derives the -wal/-shm paths from the opened database path, so all
# three files must be bind mounts; otherwise SQLite would ftruncate and mmap
# the -shm on the virtiofs share and fail with SQLITE_IOERR_SHMMAP.
map_one() {
  local db=$1 file src unit listing
  for file in "$db" "$db-wal" "$db-shm"; do
    src="$DB_STATE/$(basename "$file")"
    mkdir -p "$DB_STATE"
    sudo -u dev touch "$src" "$file"
    chown dev:dev "$src"
    chmod 0600 "$src"
    unit=$(systemd-escape -p --suffix=mount "$file")
    listing=$(systemctl list-units --type=mount --all --no-legend "$unit" 2>/dev/null || true)
    listing+=$(systemctl list-unit-files --no-legend "$unit" 2>/dev/null || true)
    if [ -n "$listing" ]; then
      # Transient/generated .mount units GC their mounts when collected; drop
      # any unit for this target so the plain bind below stays put.
      systemctl disable --now "$unit" >/dev/null 2>&1 || true
    fi
    mountpoint -q "$file" && continue
    mount --bind "$src" "$file"
    echo "map-shared-dbs: bound $src -> $file"
  done
}
shopt -s nullglob
for db in "$AGENT_DIR"/*.db; do map_one "$db"; done
MAPDB
chmod 0755 /usr/local/lib/omp-vm/map-shared-dbs.sh

# Pre-create the databases this OMP version is known to open, so the very
# first launch never initializes WAL on the share itself.
sudo -u dev bash -c 'mkdir -p /home/dev/.omp/agent && touch \
  /home/dev/.omp/agent/agent.db /home/dev/.omp/agent/history.db \
  /home/dev/.omp/agent/models.db'

cat > /etc/systemd/system/omp-vm-map-dbs.service <<'UNIT'
[Unit]
Description=Bind-mount guest-local SQLite databases into the shared OMP agent directory
Wants=-incus-agent.service
After=incus-agent.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/bash -c 'for i in $(seq 1 45); do findmnt -t virtiofs /home/dev/.omp >/dev/null 2>&1 && break; sleep 2; done; exec /usr/local/lib/omp-vm/map-shared-dbs.sh'

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/omp-vm-map-dbs.path <<'PATHUNIT'
[Unit]
Description=Watch the shared OMP agent directory for new SQLite databases

[Path]
PathChanged=/home/dev/.omp/agent

[Install]
WantedBy=multi-user.target
PATHUNIT

systemctl daemon-reload
systemctl enable omp-vm-map-dbs.service omp-vm-map-dbs.path
/usr/local/lib/omp-vm/map-shared-dbs.sh

# Redirect the version-specific cache DB locations to guest-local storage.
for line in \
  'export OMP_COMMIT_CACHE_DB="$HOME/.omp-vm-state/commit-cache.db"' \
  'export OMP_GITHUB_CACHE_DB="$HOME/.omp-vm-state/github-cache.db"' \
  'export OMP_AUTORESEARCH_DB_DIR="$HOME/.omp-vm-state"'
do
  grep -qxF "$line" "$BASHRC_PATH" || echo "$line" >> "$BASHRC_PATH"
  grep -qxF "$line" "$PROFILE_PATH" || echo "$line" >> "$PROFILE_PATH"
done

# ---------------------------------------------------------------- 8. nix (Lix)
test -e /nix || \
  curl --proto '=https' --tlsv1.2 -sSf -L https://install.lix.systems/lix | \
sh -s -- install linux --no-confirm
# The installer's profile script only adds the nix PATH when
# __ETC_PROFILE_NIX_SOURCED is unset; SSH sessions inherit that guard from the
# sshd environment (same effect the tmux hook counters), so login shells would
# otherwise lose nix from PATH. Our own guard is idempotent and environment-
# independent.
cat > /etc/profile.d/omp-vm-nix-path.sh <<'NIXPATH'
case ":$PATH:" in
  *":/nix/var/nix/profiles/default/bin:"*) ;;
  *) PATH="/nix/var/nix/profiles/default/bin:$PATH" ;;
esac
NIXPATH
chmod 0644 /etc/profile.d/omp-vm-nix-path.sh
runas git config --global user.name "omp"
runas git config --global user.email "omp@local"

# ---------------------------------------------------------------- 9. sshd policy
SSHD_DROPIN=/etc/ssh/sshd_config.d/00-omp-vm.conf
cat > "$SSHD_DROPIN" <<'DROPIN'
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
X11Forwarding yes
X11UseLocalhost yes
# Let ./vm ssh -X pin the cookie store to a fixed path via SetEnv; with the
# default, sshd merges session cookies into ~/.Xauthority and removes them
# at logout, breaking X11 in other live forwarded sessions (openssh #11376).
AcceptEnv XAUTHORITY
DROPIN
chmod 0644 "$SSHD_DROPIN"
mkdir -p /run/sshd
sshd -t
SSHD_EFFECTIVE=$(sshd -T)
grep -q '^x11forwarding yes$' <<<"$SSHD_EFFECTIVE" || fail "effective sshd config lost X11Forwarding"
grep -q '^passwordauthentication no$' <<<"$SSHD_EFFECTIVE" || fail "effective sshd config lost PasswordAuthentication"
systemctl restart ssh
touch /usr/local/lib/omp-vm/.provision-ok
echo "provision: done"
