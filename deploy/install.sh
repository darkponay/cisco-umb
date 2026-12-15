#!/usr/bin/env bash
# Install or update Cisco UMB on Debian 13, on a host set up by cisco-apps. As root:
#
#   bash /opt/cisco-umb/src/deploy/install.sh [--dry-run] [--host svc.example.net] [--repo URL]
#
# cisco-apps comes first (its README.md, "Install on Debian 13"), at level 3 or later: it installs
# every Debian package Cisco UMB needs (git, Python, Apache and its modules...), the host's two sites,
# CUCM's images and the host's root page, https://<host>/. This script checks it (cisco-apps-update
# --require), then adds only Cisco UMB's own pieces: its system user, its code and service, its
# bootstrap file, its two Apache snippets in the folders of cisco-apps' sites, and its product file
# (the root page then lists Cisco UMB). It installs no Debian package, and never writes cisco-apps'
# files, the host's sites or another application's files.
#
# Run it from a clone of the repository in /opt/cisco-umb/src (README.md, "Install on Debian 13"): the
# code is used where it is (to upgrade: git -C /opt/cisco-umb/src pull --ff-only, then this script).
# From a copy elsewhere (path/to/cisco-umb), it copies that copy to /opt/cisco-umb/src; alone (not in
# a copy of the repository), it clones --repo (default: the public GitHub repository) into
# /opt/cisco-umb/src, or updates that clone. Each time:
#   - the host's name is checked before anything is changed: once installed, it is the one of
#     /etc/cisco-umb/config.toml (web.admin_base_url; another --host is refused); else --host,
#     else cisco-apps' (cisco-apps-update --host), else asked;
#   - /etc/cisco-umb/config.toml is left as it is;
#   - the systemd unit is replaced by Cisco UMB's (the one it replaces is kept as
#     cisco-umb.service.old; local changes go in "systemctl edit cisco-umb");
#   - an Apache snippet or the product file (the host's root page) that differs from Cisco UMB's
#     is shown, and replaced (kept as .bak) only if you say so; without a terminal, it is kept;
#   - cisco-umb is restarted; apache2 only if Cisco UMB's snippets or www-data's groups changed;
#   - a setup code is printed only while Cisco UMB is not set up.
#
# No secret file at any point: the addresses of CUCM, Unity Connection and the Stalwart servers,
# Cisco UMB's accounts, their passwords and keys, and every other setting are set on the config
# page, the first time with its setup wizard, opened with the one-time code printed at the end
# ("cisco-umb setup-code" prints a new one).
#
# --dry-run: says what each step would do, changes nothing (it may be run as any user).

set -euo pipefail

REPO_URL="https://github.com/darkponay/cisco-umb.git"
PREFIX=/opt/cisco-umb
SRC=$PREFIX/src
VENV=$PREFIX/venv
STATE=/var/lib/cisco-umb
ETC=/etc/cisco-umb
CONFIG=$ETC/config.toml
UNIT=/etc/systemd/system/cisco-umb.service
SOCKET=/run/cisco-umb/http.sock
APACHE=/etc/apache2
# cisco-apps, the host's foundation, and the level of it Cisco UMB relies on (cisco-apps' README.md,
# "For applications"): level 3, the first that installs every Debian package Cisco UMB needs (git, to
# clone it, included: this script installs none). It also has Cisco UMB's preset (its entry on the
# host's root page) and cisco-apps-update's --site and --host (cisco-apps 0.1.0, level 1 too, had
# neither: a level 3 cisco-apps always names its sites).
CISCO_APPS=/usr/local/sbin/cisco-apps-update
CISCO_APPS_LEVEL=3
APPS=/etc/cisco-apps.d
PRODUCT=$APPS/cisco-umb.toml             # Cisco UMB's product file: the host's root page lists it
SITE=""                                  # cisco-apps' sites: $SITE (80) and $SITE-ssl (443), as
                                         # cisco-apps-update --site names them; set by cisco_apps()
APPS_HOST=""                             # the host's name, as cisco-apps has it (--host)
EXAMPLE_HOST_RE='svc\.example\.net'      # the host name written in deploy/apache/*.conf
EXAMPLE_SITE_RE='\bsvc\b'                # and its sites' name, there too (svc.d/, svc-ssl.d/...)

DRY_RUN=0
HOST=""

say() { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
    sed -n '2,/^$/s/^# \{0,1\}//p' "$0"   # the comment above, up to its first blank line
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --host) [ $# -ge 2 ] || die "--host needs a host name"; HOST=$2; shift ;;
        --host=*) HOST=${1#--host=} ;;
        --repo) [ $# -ge 2 ] || die "--repo needs a URL"; REPO_URL=$2; shift ;;
        --repo=*) REPO_URL=${1#--repo=} ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (see --help)" ;;
    esac
    shift
done

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# A command that changes the system: with --dry-run, only printed.
run() {
    if [ "$DRY_RUN" = 1 ]; then
        printf '    would run:'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

# ask QUESTION DEFAULT (y or n): true for yes. Without a terminal, or with --dry-run: the default.
ask() {
    local question=$1 default=$2 answer hint=y/N
    [ "$default" = y ] && hint=Y/n
    if [ "$DRY_RUN" = 1 ] || [ ! -t 0 ]; then
        note "$question [$hint] -> $default (the default: no terminal, or --dry-run)"
        [ "$default" = y ]
        return
    fi
    read -r -p "$question [$hint] " answer || answer=""
    case "${answer:-$default}" in
        [yYoO]*) return 0 ;;
        *) return 1 ;;
    esac
}

lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

valid_host() {  # an ASCII host name with at least one dot (the names browsers and the services use)
    [[ $1 =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]]
}

valid_site() {  # the name of cisco-apps' sites (the host's first label)
    [[ $1 =~ ^[a-z0-9][a-z0-9-]*$ ]]
}

# ----- 1. the system, cisco-apps and the host's name ----------------------------------

check_system() {
    say "Checking the system"
    if [ "$DRY_RUN" = 1 ]; then
        note "dry run: nothing is changed; each step says what it would do"
    elif [ "$(id -u)" != 0 ]; then
        die "run as root (su - or sudo -i first, then bash $0), or with --dry-run to see the steps"
    fi
    local id="" version=""
    if [ -r /etc/os-release ]; then
        id=$(. /etc/os-release && printf '%s' "${ID:-}")
        version=$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")
    fi
    if [ "$id" = debian ] && [ "$version" = 13 ]; then
        note "Debian 13"
    else
        warn "this script is written for Debian 13, not ${id:-an unknown system} ${version}"
        if [ "$DRY_RUN" = 0 ]; then
            ask "Continue anyway?" n || die "stopped: nothing was changed"
        fi
    fi
    if [ ! -d /run/systemd/system ]; then
        [ "$DRY_RUN" = 1 ] || die "systemd is not running here: Cisco UMB runs as a systemd service"
        warn "systemd is not running here"
    fi
}

# cisco-apps: installed first, at the level Cisco UMB relies on (every Debian package it needs: git,
# Python 3.11 or later and its venv module, Apache with its modules; the host's two sites with their
# .d folders, CUCM's images). Without it, or at a lower level, nothing is changed. The name of its
# sites, where Cisco UMB's snippets go, is the one it gives (never worked out here), and so is its
# host's name.
cisco_apps() {
    say "cisco-apps, the host's foundation (Debian packages, Apache and its sites, CUCM's images): level $CISCO_APPS_LEVEL or later"
    local version needed="install or upgrade cisco-apps to level $CISCO_APPS_LEVEL (its README.md, \"Install on Debian 13\", \"Upgrade\")"
    if [ ! -x "$CISCO_APPS" ]; then
        [ "$DRY_RUN" = 1 ] || die "cisco-apps is not installed: $needed"
        warn "$CISCO_APPS is not there: $needed"
        note "without --dry-run: it stops here"
        return
    fi
    version=$("$CISCO_APPS" --version 2>/dev/null | head -n 1 || true)
    if "$CISCO_APPS" --require "$CISCO_APPS_LEVEL" >/dev/null 2>&1; then
        note "${version:-cisco-apps}: installed"
    else
        [ "$DRY_RUN" = 1 ] || die "Cisco UMB needs cisco-apps level $CISCO_APPS_LEVEL or later, not ${version:-an older one}: $needed"
        warn "Cisco UMB needs cisco-apps level $CISCO_APPS_LEVEL or later, not ${version:-an older one}: $needed"
        note "without --dry-run: it stops here"
    fi
    SITE=$("$CISCO_APPS" --site 2>/dev/null || true)
    APPS_HOST=$(lower "$("$CISCO_APPS" --host 2>/dev/null || true)")
    if ! valid_site "$SITE"; then
        [ "$DRY_RUN" = 1 ] || die "cisco-apps-update --site names no site ('$SITE'): check cisco-apps' install"
        warn "cisco-apps-update --site names no site ('$SITE')"
        SITE=""
        return
    fi
    note "its sites: $SITE (port 80) and $SITE-ssl (port 443), for ${APPS_HOST:-its host}"
}

ask_host() {
    local default answer
    if [ -z "$HOST" ] && [ -n "$APPS_HOST" ]; then
        HOST=$APPS_HOST                  # cisco-apps' host, without asking (another one: --host)
        return
    fi
    default=${HOST:-$(hostname -f 2>/dev/null || hostname 2>/dev/null || true)}
    default=$(lower "$default")
    if [ -z "$HOST" ] && [ "$DRY_RUN" = 0 ] && [ -t 0 ]; then
        read -r -p "Host name of Cisco UMB (the config page, and the address Unity Connection and Stalwart call) [$default]: " answer || answer=""
        HOST=${answer:-$default}
    else
        HOST=$default
    fi
    HOST=$(lower "$HOST")
}

# The host's name, before anything is changed (the bootstrap file and Apache's snippets are written
# for it): once installed, the one of the bootstrap file's web.admin_base_url (another --host is
# refused); else --host, else cisco-apps' host, else asked (default: hostname -f). Always in lower case.
find_host() {
    say "The host's name"
    local found=""
    HOST=$(lower "$HOST")
    if [ -e "$CONFIG" ]; then
        if [ -r "$CONFIG" ]; then
            found=$(sed -n 's|^[[:space:]]*admin_base_url[[:space:]]*=[[:space:]]*"https://\([^/:"]*\).*|\1|p' "$CONFIG" |
                    head -n 1 || true)
            found=$(lower "$found")
        else
            note "$CONFIG cannot be read by this user: the host it names is not known here"
        fi
    fi
    if [ -n "$found" ]; then
        if [ -n "$HOST" ] && [ "$HOST" != "$found" ]; then
            die "Cisco UMB is installed for $found (web.admin_base_url in $CONFIG), not $HOST: to move it, edit web.admin_base_url there first"
        fi
        HOST=$found
        note "$HOST (web.admin_base_url in $CONFIG)"
    else
        ask_host
    fi
    valid_host "$HOST" || die "not a full host name: '$HOST' (give one with --host, e.g. --host svc.example.net)"
    if [ -z "$SITE" ]; then
        SITE=${HOST%%.*}
        note "cisco-apps' sites taken as $SITE and $SITE-ssl (the host's first label) for this dry run"
    fi
    if [ -n "$APPS_HOST" ] && [ "$HOST" != "$APPS_HOST" ]; then
        warn "cisco-apps' sites $SITE and $SITE-ssl are for $APPS_HOST, Cisco UMB's addresses for $HOST: a ServerAlias of theirs must name $HOST"
    fi
    note "Cisco UMB's addresses: http://$HOST/umb/hook/<service> and http://$HOST/umb/cuni (Stalwart, Unity Connection),"
    note "https://$HOST/umb/ (the config page; http://$HOST/umb/ redirects there)"
}

# ----- 2. where the code comes from -------------------------------------------

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
CHECKOUT=$(cd "$HERE/.." && pwd)
# copy: from the repository this script is in (the clone in $SRC itself, the usual way, or a copy
# elsewhere); clone: git clone/pull --repo into $SRC (git comes with cisco-apps: this script installs
# no Debian package).
FROM=clone
CODE=$SRC       # where the files below are read from (config.example.toml, deploy/...)

find_code() {
    if [ -f "$CHECKOUT/pyproject.toml" ] && grep -q '^name = "cisco-umb"' "$CHECKOUT/pyproject.toml"; then
        FROM=copy
        CODE=$CHECKOUT
    elif [ -z "$REPO_URL" ]; then
        die "no repository to clone: run this script from a clone of the repository, or give --repo URL"
    fi
}

system_user() {
    say "The cisco-umb system user"
    if getent passwd cisco-umb >/dev/null 2>&1; then
        note "cisco-umb exists"
    else
        run useradd --system --user-group --home-dir "$STATE" --no-create-home --shell /usr/sbin/nologin cisco-umb
    fi
}

copy_code() {
    say "The code: $SRC"
    if [ "$FROM" = clone ]; then
        if [ -d "$SRC/.git" ]; then
            run git -C "$SRC" pull --ff-only
        elif [ -e "$SRC" ]; then
            # An earlier install's copy: never replaced by a clone without the admin.
            local fix="move it aside and clone (README.md, \"Upgrade an existing install\"), or run $SRC/deploy/install.sh"
            [ "$DRY_RUN" = 1 ] || die "$SRC is there but is not a git clone: $fix"
            warn "$SRC is there but is not a git clone: without --dry-run, it stops here"
            note "$fix"
        else
            run install -d -m 755 "$PREFIX"
            run git clone "$REPO_URL" "$SRC"
        fi
        return
    fi
    # -ef: the same folder however its path is written (/opt/cisco-umb/./src, a link to it...).
    # Copied onto itself, the clone would become a copy (no .git): no more git pull.
    if [ "$CHECKOUT" -ef "$SRC" ]; then
        note "running from $SRC: the code is already there"
        if [ -d "$SRC/.git" ]; then
            note "to upgrade it: git -C $SRC pull --ff-only, then this script again"
        else
            note "$SRC is a copy, not a git clone: to upgrade from GitHub, move it aside and clone"
            note "(README.md, \"Upgrade an existing install\")"
        fi
        return
    fi
    if [ -d "$SRC/.git" ]; then
        warn "$SRC is a git clone (an earlier install)"
        if [ "$DRY_RUN" = 1 ]; then
            note "without --dry-run: asks whether to replace it with a copy of $CHECKOUT (no: it stops here)"
        else
            ask "Replace it with a copy of $CHECKOUT?" n ||
                die "stopped: update that clone (git -C $SRC pull --ff-only) and run $SRC/deploy/install.sh"
        fi
    fi
    note "copied from $CHECKOUT (without .git, .venv, build files), owned by root"
    run install -d -m 755 "$PREFIX"
    run rm -rf "$SRC.new"
    run install -d -m 755 "$SRC.new"
    if [ "$DRY_RUN" = 1 ]; then
        note "would copy $CHECKOUT to $SRC.new with tar"
    else
        # Never the local configuration or data a test checkout may hold (.gitignore): a
        # config.toml, secrets/, a cisco-umb.db (its secret table holds passwords and keys); and,
        # while its files are in the repository, the Docker bridge's .env, data/ and *.sqlite3.
        tar -C "$CHECKOUT" --exclude=.git --exclude=.venv --exclude=__pycache__ --exclude='*.egg-info' \
            --exclude=./build --exclude=./dist --exclude=./config.toml --exclude=./secrets \
            --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' --exclude='*.db.bak*' \
            --exclude=./.env --exclude=./data --exclude='*.sqlite3*' \
            --exclude=.pytest_cache -cf - . | tar -C "$SRC.new" --no-same-owner -xf -
    fi
    run chmod -R u=rwX,go=rX "$SRC.new"
    if [ -e "$SRC" ]; then
        run rm -rf "$SRC.old"
        run mv "$SRC" "$SRC.old"
    fi
    run mv "$SRC.new" "$SRC"
    run rm -rf "$SRC.old"
}

python_env() {
    say "The Python environment: $VENV"
    [ -x "$VENV/bin/python" ] || run python3 -m venv "$VENV"
    # pip builds the wheel in $SRC, the long-lived git clone: setuptools reuses its build/ folder and
    # never removes a file from it, so a module deleted upstream would stay in the wheel after a git
    # pull. Built from scratch each time.
    run rm -rf "$SRC/build"
    run "$VENV/bin/pip" install --quiet --disable-pip-version-check --upgrade "$SRC"
    run ln -sfn "$VENV/bin/cisco-umb" /usr/local/bin/cisco-umb
    note "the command line: sudo -u cisco-umb cisco-umb ... (as the cisco-umb user)"
}

# ----- 3. the database and the bootstrap file ---------------------------------

state_dir() {
    say "The database folder: $STATE (0700, cisco-umb)"
    run install -d -m 700 -o cisco-umb -g cisco-umb "$STATE"
}

# The host, $HOST, is find_host()'s: checked before anything was changed.
bootstrap_file() {
    say "The bootstrap file: $CONFIG"
    run install -d -m 755 "$ETC"
    if [ -e "$CONFIG" ]; then
        note "already there: kept (never overwritten)"
        return
    fi
    if [ ! -f "$CODE/config.example.toml" ]; then
        note "would write it from $CODE/config.example.toml (not there yet: the code is cloned first)"
        return
    fi
    {
        printf '# Written by deploy/install.sh on %s for %s.\n' "$(date +%Y-%m-%d)" "$HOST"
        sed "s/svc\.example\.net/$HOST/g" "$CODE/config.example.toml"
    } > "$TMP/config.toml"
    note "the database, the socket, and the config page's address: https://$HOST/umb"
    note "(every other setting is set on the config page)"
    run install -m 640 -o root -g cisco-umb "$TMP/config.toml" "$CONFIG"
}

# ----- 4. the service -----------------------------------------------------------

service() {
    say "The systemd unit: $UNIT"
    local unit=$CODE/deploy/systemd/cisco-umb.service
    if [ ! -f "$unit" ]; then
        note "would install $unit (not there yet: the code is cloned first)"
    elif [ -f "$UNIT" ] && cmp -s "$unit" "$UNIT"; then
        note "unchanged"
    else
        if [ -f "$UNIT" ]; then
            note "replaced by Cisco UMB's version; the old one is kept as $UNIT.old"
            note "(local changes belong in a drop-in: systemctl edit cisco-umb)"
            run cp -p "$UNIT" "$UNIT.old"
        fi
        run install -m 644 "$unit" "$UNIT"
    fi
    run systemctl daemon-reload
    run systemctl enable cisco-umb
    run systemctl restart cisco-umb
    if [ "$DRY_RUN" = 1 ]; then
        return
    fi
    # Where it listens, as the kept config.toml says (an existing install may use another socket,
    # or TCP: listen_socket = "").
    local i sock
    sock=$(sed -n 's|^[[:space:]]*listen_socket[[:space:]]*=[[:space:]]*"\([^"]*\)".*|\1|p' "$CONFIG" | head -n 1)
    for i in $(seq 1 30); do
        if [ -n "$sock" ]; then
            [ -S "$sock" ] && break
        else
            systemctl is-active --quiet cisco-umb && break
        fi
        sleep 0.5
    done
    if { [ -n "$sock" ] && [ ! -S "$sock" ]; } || ! systemctl is-active --quiet cisco-umb; then
        journalctl -u cisco-umb -n 30 --no-pager || true
        die "Cisco UMB did not start (above: its last log lines; systemctl status cisco-umb)"
    fi
    note "running, listening on ${sock:-the TCP address of $CONFIG}"
}

# ----- 5. Apache and the host's root page ---------------------------------------

PLACED=()         # the files place wrote: "new DEST", or "bak DEST" (DEST.bak: the one it replaced)
CHANGED=0         # place wrote a file
GROUP_CHANGED=0   # www-data joined the cisco-umb group

# place REL DEST: deploy/REL, written for $HOST and $SITE, at DEST; a different DEST is replaced only
# if the admin says so.
place() {
    local file=$CODE/deploy/$1 dest=$2 new
    new=$TMP/$(basename "$dest")
    if [ ! -f "$file" ]; then
        note "would write $dest (not there yet: the code is cloned first)"
        return
    fi
    # $HOST and $SITE: checked by valid_host and valid_site, safe here. The host is held as a newline
    # (no line has one) while the sites' name is written: the example host holds that name.
    sed -e "s/$EXAMPLE_HOST_RE/\n/g" -e "s/$EXAMPLE_SITE_RE/$SITE/g" -e "s/\n/$HOST/g" "$file" > "$new"
    if [ ! -e "$dest" ]; then
        note "$dest: written"
        run install -m 644 "$new" "$dest"
        PLACED+=("new $dest")
        CHANGED=1
    elif cmp -s "$new" "$dest"; then
        note "$dest: unchanged"
    else
        note "$dest differs from Cisco UMB's version:"
        diff -u "$dest" "$new" | sed 's/^/      /' | head -n 80 || true
        if ask "Replace $dest (kept as $dest.bak)?" n; then
            run cp -p "$dest" "$dest.bak"
            run install -m 644 "$new" "$dest"
            PLACED+=("bak $dest")
            CHANGED=1
        else
            note "$dest: kept as it is"
        fi
    fi
}

# take_back: Apache refused what place wrote. Each file it replaced comes back from its .bak; each
# new one is removed.
take_back() {
    local entry dest
    for entry in "${PLACED[@]}"; do
        dest=${entry#* }
        if [ "${entry%% *}" = bak ]; then
            run mv -f "$dest.bak" "$dest"
        else
            run rm -f "$dest"
        fi
        note "$dest: taken back"
    done
    PLACED=()
}

# Only Cisco UMB's own pieces: cisco-apps enabled the modules and the sites, and made their folders.
apache() {
    say "Apache: Cisco UMB's snippets in the folders of cisco-apps' sites $SITE (port 80) and $SITE-ssl (port 443)"
    local folder
    for folder in "$APACHE/$SITE.d" "$APACHE/$SITE-ssl.d"; do
        if [ ! -d "$folder" ]; then
            [ "$DRY_RUN" = 1 ] || die "$folder is not there: cisco-apps makes it (its deploy/install.sh)"
            warn "$folder is not there (cisco-apps makes it): without --dry-run, it stops here"
        fi
    done
    if id -nG www-data 2>/dev/null | tr ' ' '\n' | grep -x cisco-umb >/dev/null; then
        note "www-data is in the cisco-umb group (it opens the socket)"
    else
        run usermod -aG cisco-umb www-data
        GROUP_CHANGED=1
    fi
    # Cisco UMB's own snippets only: cisco-apps owns Apache, its modules and the host's two sites.
    place apache/cisco-umb.conf "$APACHE/$SITE.d/cisco-umb.conf"
    place apache/cisco-umb-ssl.conf "$APACHE/$SITE-ssl.d/cisco-umb-ssl.conf"
    if [ "$CHANGED" = 0 ] && [ "$GROUP_CHANGED" = 0 ]; then
        note "Apache: nothing changed, not restarted"
        return
    fi
    if ! run apache2ctl configtest; then
        # Cisco UMB shares this Apache: never leave it a configuration it refuses.
        [ ${#PLACED[@]} -gt 0 ] ||
            die "Apache refuses its configuration (not Cisco UMB's snippets: unchanged); Apache was not restarted"
        take_back
        run apache2ctl configtest || true
        die "Apache refused Cisco UMB's snippets: they were taken back, Apache was not restarted"
    fi
    run systemctl restart apache2   # a restart, not a reload: www-data's new group
}

# Cisco UMB's product file (cisco-apps' README.md, "Product files"; a comment only: cisco-apps has
# Cisco UMB's preset) in cisco-apps' folder, which Cisco UMB never creates; then cisco-apps-update,
# which rebuilds the page and fetches CUCM's missing images.
register() {
    say "The host's root page, https://$HOST/: Cisco UMB's product file $PRODUCT"
    place cisco-apps/cisco-umb.toml "$PRODUCT"
    if ! run "$CISCO_APPS"; then
        warn "cisco-apps-update failed (above): the root page may not list Cisco UMB yet; run $CISCO_APPS once fixed"
    fi
}

# ----- 6. the setup code ----------------------------------------------------------

setup_code() {
    say "The config page's setup"
    local command=("$VENV/bin/cisco-umb" -c "$CONFIG" setup-code --if-needed)
    if [ "$DRY_RUN" = 1 ]; then
        printf '    would run: runuser -u cisco-umb --'
        printf ' %q' "${command[@]}"
        printf '\n'
    else
        (cd / && runuser -u cisco-umb -- "${command[@]}") || die "no setup code (see above)"
    fi
}

main() {
    check_system
    cisco_apps
    find_code
    find_host
    system_user
    copy_code
    CODE=$SRC
    [ "$DRY_RUN" = 1 ] && [ "$FROM" = copy ] && CODE=$CHECKOUT   # not copied: read from the checkout
    python_env
    state_dir
    bootstrap_file
    service
    apache
    register
    setup_code
    say "Done"
    note "Next: open the setup address above with the code, if one was printed (Cisco UMB's CUCM account and"
    note "its Unity Connection service account must exist: \"CUCM setup\" and \"Unity Connection setup\" in"
    note "$SRC/README.md); after “Finish”: add each Stalwart server in Unified Messaging > Unified Messaging"
    note "Services, then its Unified Messaging accounts"
    note "Then: sudo -u cisco-umb cisco-umb check. https://$HOST/ (cisco-apps' root page) lists Cisco UMB."
}

main
