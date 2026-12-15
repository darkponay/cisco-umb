"""The installer (deploy/install.sh), the bootstrap file it writes (config.example.toml), the
systemd unit, the two Apache snippets and the product file of the host's root page: Cisco PDM's
checks, and the cisco-apps contract (cisco-apps' README.md, "For applications", level 3):
cisco-apps owns every Debian package, Apache, its modules, the host's two sites and CUCM's images;
Cisco UMB's installer requires it, installs no package, takes the sites' name and the host's from it
(cisco-apps-update --site, --host), checks the host before any change, adds only its own snippets (in
the sites' folders, which it checks) and its product file, and restarts Apache only after a change
and a passed configtest."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import pytest

from ciscoumb import config as config_mod
from ciscoumb.config import BOOTSTRAP, PAGE_SETTINGS
from ciscoumb.web import theme

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
INSTALL = DEPLOY / "install.sh"
# The bootstrap file's example (as tests.test_cli's EXAMPLE, without importing the command line).
EXAMPLE = ROOT / "config.example.toml"
UNIT = DEPLOY / "systemd" / "cisco-umb.service"
PORT_80 = DEPLOY / "apache" / "cisco-umb.conf"
PORT_443 = DEPLOY / "apache" / "cisco-umb-ssl.conf"
PRODUCT = DEPLOY / "cisco-apps" / "cisco-umb.toml"
WEB = ROOT / "src" / "ciscoumb" / "web"
# What cisco-apps provides at each level in /var/www/cisco-apps/cucm/ (its README.md, "CUCM's images";
# its bin/cisco-apps-update, CUCM_IMAGES): levels 2 (Cisco PRC's preset) and 3 (the Debian packages)
# add no image. A page that needs another image needs the cisco-apps level that adds it: add that
# level's names here, and raise CISCO_APPS_LEVEL in deploy/install.sh.
LEVEL_1_IMAGES = frozenset({
    "HeaderBegLTR.gif", "HeaderMidLTR.gif", "HeaderEndLTR.gif", "ciscoLogo12pxMargin.gif", "down-arrow.gif",
    "menuItemBg.gif", "toolbarGradient.gif", "Save24.gif", "RowDelete24.gif", "Delete24.gif", "New24.gif",
    "Back24.gif", "Information24.gif", "Warning24.gif", "Stop24.gif", "About24.gif", "required.gif",
    "SortAscending16.gif", "RowSelectAll24.gif", "Unlock24.gif", "Play24.gif", "masthead.jpg",
    "directory_number.gif", "favicon.ico", "ciscologo.gif",
})
CISCO_APPS_IMAGES = {1: LEVEL_1_IMAGES, 2: LEVEL_1_IMAGES, 3: LEVEL_1_IMAGES}
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="no bash here")


# ----- the bootstrap file and the installer -----------------------------------------------


def bootstrap_part(host: str = "svc.example.net") -> str:
    """What deploy/install.sh writes: config.example.toml, for this host."""
    return EXAMPLE.read_text(encoding="utf-8").replace("svc.example.net", host)


def test_the_installers_bootstrap_file_has_only_bootstrap_settings_and_starts_in_setup_mode(tmp_path):
    data = tomllib.loads(bootstrap_part())
    keys = {f"{section}.{name}" for section, values in data.items() for name in values}
    assert keys == {"database.path", "web.listen_socket", "web.listen_host", "web.listen_port", "web.trusted_proxies",
                    "web.admin_base_url"}
    assert keys <= set(BOOTSTRAP)
    path = tmp_path / "config.toml"
    path.write_text(bootstrap_part("voice.example.test"), encoding="utf-8")
    cfg = config_mod.load(path)
    assert not cfg.cucm_set and cfg.web.admin_base_url == "https://voice.example.test/umb"
    assert cfg.database.path.as_posix() == "/var/lib/cisco-umb/cisco-umb.db"
    assert all(cfg.origins[k] == "default" for k in PAGE_SETTINGS) and cfg.notes == ()


def test_the_example_holds_the_bootstrap_settings_only():
    data = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))
    assert {f"{s}.{n}" for s, values in data.items() for n in values} == set(BOOTSTRAP)
    assert "Fallbacks" not in EXAMPLE.read_text(encoding="utf-8")


def test_the_installer_writes_the_whole_example():
    script = INSTALL.read_text(encoding="utf-8")
    assert 'sed "s/svc\\.example\\.net/$HOST/g" "$CODE/config.example.toml"' in script
    assert "MARKER" not in script and "Fallbacks" not in script
    assert "\r\n" not in script and script.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in script and "--dry-run" in script
    assert "setup-code --if-needed" in script and "runuser -u cisco-umb" in script
    # No secret file at any point: nothing creates a secrets folder or writes a password.
    # (the only other mentions: the local files a test checkout may hold, never copied)
    copied = script.replace("--exclude=./secrets", "").replace("config.toml, secrets/, a cisco-umb.db", "")
    assert "secrets" not in copied
    assert "ask-password" not in script and "cucm_password" not in script and "cuc_password" not in script


@needs_bash
def test_the_installer_is_valid_bash():
    result = subprocess.run([BASH, "-n", INSTALL.name], cwd=INSTALL.parent, capture_output=True,
                            text=True, timeout=60)
    assert result.returncode == 0, result.stderr


@needs_bash
def test_the_installers_help_is_its_whole_header_comment():
    """usage() prints the header comment: from its second line up to its first blank line."""
    lines = INSTALL.read_text(encoding="utf-8").split("\n")
    end = next(n for n, line in enumerate(lines) if not line.startswith("#"))  # the 1-based last header line
    assert lines[end] == ""  # the header ends on a blank line, where usage()'s sed range stops
    assert "    sed -n '2,/^$/s/^# \\{0,1\\}//p' \"$0\"   # the comment above, up to its first blank line" in lines
    result = subprocess.run([BASH, INSTALL.name, "--help"], cwd=INSTALL.parent, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[:-1] == [re.sub(r"^# ?", "", line) for line in lines[1:end]]
    assert result.stdout.startswith("Install or update Cisco UMB on Debian 13, on a host set up by cisco-apps.")


def test_the_systemd_unit_restarts_cisco_umb_after_a_saved_setting():
    unit = UNIT.read_text(encoding="utf-8")
    assert "RestartForceExitStatus=75" in unit and "StateDirectoryMode=0700" in unit
    assert "LoadCredential" not in unit  # no secret given to the service
    # A hook in progress may finish; on the host it shares with Cisco PDM, Cisco UMB yields first.
    assert "\nTimeoutStopSec=30\n" in unit and re.search(r"^MemoryMax=\d+M$", unit, re.M)


def test_the_bootstrap_file_the_unit_the_snippets_and_the_installer_agree_on_the_socket():
    socket = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))["web"]["listen_socket"]
    assert socket == "/run/cisco-umb/http.sock"
    unit = UNIT.read_text(encoding="utf-8")
    assert "\nRuntimeDirectory=cisco-umb\n" in unit and "\nUser=cisco-umb\nGroup=cisco-umb\n" in unit
    assert "\nExecStart=/opt/cisco-umb/venv/bin/cisco-umb --config /etc/cisco-umb/config.toml serve\n" in unit
    for path in (PORT_80, PORT_443):
        sockets = re.findall(r'^ProxyPass +\S+ "unix:([^|"]+)\|', path.read_text(encoding="utf-8"), re.M)
        assert sockets and set(sockets) == {socket}, path.name
    assert f"\nSOCKET={socket}\n" in INSTALL.read_text(encoding="utf-8")


def test_the_apache_rule_keeps_every_cisco_umb_cookie_from_the_sites_other_services():
    """deploy/apache/cisco-umb-ssl.conf strips Cisco UMB's __Host- cookies (Path=/, as the prefix requires)
    from the requests to the site's other paths: each of them, and only them (Cisco PDM's are its own)."""
    from ciscoumb.web.setup import SETUP_COOKIE
    from ciscoumb.web.views import COOKIE

    assert (COOKIE, SETUP_COOKIE) == ("__Host-cisco-umb", "__Host-cisco-umb-setup")
    conf = PORT_443.read_text(encoding="utf-8")
    block = re.search(r'<LocationMatch "([^"]+)">\s*RequestHeader edit\* Cookie "([^"]+)" ""\s*</LocationMatch>', conf)
    assert block, "the cookie rule"
    paths, cookie = re.compile(block.group(1)), re.compile(block.group(2))
    assert paths.search("/other/") and paths.search("/") and paths.search("/umbx") and paths.search("/pdm/")
    assert not paths.search("/umb/n/") and not paths.search("/umb")
    for name in (COOKIE, SETUP_COOKIE):
        for header in (f"a=1; {name}=x; b=2", f"{name}=x; b=2", f"a=1; {name}=x"):
            left = [c.strip().split("=", 1)[0] for c in cookie.sub("", header).split(";") if c.strip()]
            assert left == [c.split("=")[0] for c in ("a=1", "b=2") if c in header], (name, header, left)
    for other in ("a=1; __Host-cisco-umbX=1", "__Host-cisco-umb-lang=de; b=2", "x__Host-cisco-umb=1",
                  "__Host-cisco-pdm=1; b=2", "a=1; __Host-cisco-pdm-setup=1"):
        assert cookie.sub("", other) == other, other


# ----- the cisco-apps contract ----------------------------------------------------------


def function(script: str, name: str) -> str:
    """The body of the installer's shell function NAME."""
    found = re.search(rf"^{name}\(\) \{{\n(.*?)^\}}\n", script, re.M | re.S)
    assert found, name
    return found.group(1)


def test_the_installer_requires_cisco_apps_first_and_rebuilds_its_page():
    script = INSTALL.read_text(encoding="utf-8")
    lines = script.split("\n")
    assert "CISCO_APPS=/usr/local/sbin/cisco-apps-update" in lines and "CISCO_APPS_LEVEL=3" in lines
    assert "APPS=/etc/cisco-apps.d" in lines
    assert any(line.startswith("PRODUCT=$APPS/cisco-umb.toml ") for line in lines)
    # The sites' name and the host's are cisco-apps' own: never worked out here, never written in
    # (the one exception: a dry run without cisco-apps takes the host's first label).
    assert any(line.startswith('SITE="" ') for line in lines)
    assert sorted(set(re.findall(r"\bSITE=(\S+)", script))) == ['""', '$("$CISCO_APPS"', "${HOST%%.*}"]
    cisco_apps = function(script, "cisco_apps")
    assert 'SITE=$("$CISCO_APPS" --site 2>/dev/null || true)' in cisco_apps
    assert 'APPS_HOST=$(lower "$("$CISCO_APPS" --host 2>/dev/null || true)")' in cisco_apps
    assert '"$CISCO_APPS" --require "$CISCO_APPS_LEVEL"' in cisco_apps
    register = function(script, "register")
    assert '    place cisco-apps/cisco-umb.toml "$PRODUCT"\n    if ! run "$CISCO_APPS"; then\n' in register
    steps = [line.strip() for line in function(script, "main").splitlines()]
    order = ["check_system", "cisco_apps", "find_code", "find_host", "system_user", "copy_code",
             "python_env", "state_dir", "bootstrap_file", "service", "apache", "register", "setup_code"]
    assert [step for step in steps if step in order] == order


def test_the_wheel_is_built_without_an_earlier_builds_files():
    """pip builds in the long-lived clone, whose build/ setuptools reuses and never empties: a module
    deleted upstream would stay in the wheel after a git pull. python_env removes it just before."""
    lines = function(INSTALL.read_text(encoding="utf-8"), "python_env").splitlines()
    pip = next(i for i, line in enumerate(lines) if line.startswith('    run "$VENV/bin/pip" install '))
    assert lines[pip].endswith(' "$SRC"')
    assert lines[pip - 1] == '    run rm -rf "$SRC/build"'


def test_the_installer_says_how_to_run_it_as_root():
    """As README.md runs it: bash $0, as root, works whether or not the file is executable (a copy or a
    checkout may have lost its mode); "sudo $0" would not, and sudo may not be set up for the admin."""
    check_system = function(INSTALL.read_text(encoding="utf-8"), "check_system")
    assert ('die "run as root (su - or sudo -i first, then bash $0), or with --dry-run to see the steps"'
            in check_system)
    assert "sudo $0" not in check_system


def test_the_bootstrap_file_has_no_host_logic_left():
    """The host is find_host()'s, checked before anything is changed: bootstrap_file only uses it."""
    body = function(INSTALL.read_text(encoding="utf-8"), "bootstrap_file")
    assert "ask_host" not in body and "admin_base_url" not in body and "found" not in body
    assert '"$HOST"' in body


def test_the_installer_leaves_apache_and_the_hosts_sites_to_cisco_apps():
    script = INSTALL.read_text(encoding="utf-8")
    for word in ("a2enmod", "a2ensite", "a2dissite", "sites-available", "sites-enabled", "ssl-cert", "PACKAGES"):
        assert word not in script, word
    # No Debian package at all, git included: cisco-apps installs them (level 3).
    for word in ("apt-get", "apt ", "dpkg", "packages()"):
        assert word not in script, word
    # Never the host's two site files, never cisco-apps' folder: the only .conf files it names are
    # Cisco UMB's two snippets.
    assert "$SITE.conf" not in script and "$SITE-ssl.conf" not in script
    assert set(re.findall(r"[\w$-]+\.conf\b", script)) == {"cisco-umb.conf", "cisco-umb-ssl.conf"}
    assert not re.search(r"install -d[^\n]*(\$APPS|cisco-apps\.d)", script)
    # It writes Cisco UMB's two snippets and its product file, and nothing else of Apache's or cisco-apps'.
    assert re.findall(r"^ *place (\S+) (\S+)$", script, re.M) == [
        ("apache/cisco-umb.conf", '"$APACHE/$SITE.d/cisco-umb.conf"'),
        ("apache/cisco-umb-ssl.conf", '"$APACHE/$SITE-ssl.d/cisco-umb-ssl.conf"'),
        ("cisco-apps/cisco-umb.toml", '"$PRODUCT"'),
    ]
    assert sorted(path.name for path in (DEPLOY / "apache").iterdir()) == ["cisco-umb-ssl.conf", "cisco-umb.conf"]


def test_apache_is_restarted_only_after_a_change_and_a_passed_configtest():
    script = INSTALL.read_text(encoding="utf-8")
    apache = function(script, "apache")
    assert script.count("systemctl restart apache2") == 1 and "reload apache2" not in script
    unchanged = apache.index('if [ "$CHANGED" = 0 ] && [ "$GROUP_CHANGED" = 0 ]; then')
    configtest = apache.index("if ! run apache2ctl configtest; then")
    back = apache.index("        take_back\n")
    restart = apache.index("    run systemctl restart apache2")
    assert unchanged < configtest < back < restart
    assert 'die "Apache refused Cisco UMB\'s snippets: they were taken back, Apache was not restarted"' in apache


# The installer's functions run for real (bash), with these stand-ins: each logs its call to $CALLS.
# apache2ctl exits with the next code of $CONFIGTEST (0 once they are used up); id gives www-data's
# groups ($WWW_GROUPS); cisco-apps-update gives its level ($FAKE_LEVEL), its sites' name ($FAKE_SITE)
# and its host ($FAKE_HOST), and rebuilds the page (exit $FAKE_REBUILD).
STAND_INS = {
    "apache2ctl": 'echo "apache2ctl $*" >> "$CALLS"\n'
                  'n=$(grep -c "^apache2ctl" "$CALLS")\n'
                  'code=$(printf "%s\\n" $CONFIGTEST | sed -n "${n}p")\n'
                  'exit "${code:-0}"\n',
    "systemctl": 'echo "systemctl $*" >> "$CALLS"\n',
    "usermod": 'echo "usermod $*" >> "$CALLS"\n',
    "cisco-apps-update": 'echo "cisco-apps-update $*" >> "$CALLS"\n'
                         'level=${FAKE_LEVEL:-3}\n'
                         'case "${1:-}" in\n'
                         '    --version) echo "cisco-apps 0.3.0 (level $level)" ;;\n'
                         '    --require) [ "$2" -le "$level" ] ;;\n'
                         '    --site) echo "${FAKE_SITE-voice}" ;;\n'
                         '    --host) echo "${FAKE_HOST-voice.example.test}" ;;\n'
                         '    "") exit "${FAKE_REBUILD:-0}" ;;\n'
                         '    *) exit 2 ;;\n'
                         'esac\n',
    "id": '[ "$1" = -nG ] && echo "$WWW_GROUPS"\n',
}
# cisco-apps' sites and host for the tests: not the example's (svc, svc.example.net), so that the
# snippets are seen to be written for them.
SITE = "voice"
HOST = "voice.example.test"
SITE_80 = f"apache/{SITE}.d/cisco-umb.conf"
SITE_443 = f"apache/{SITE}-ssl.d/cisco-umb-ssl.conf"


def host(tmp_path: Path, *, folders: bool = True) -> Path:
    """A host where cisco-apps is installed, under tmp_path: the two sites' .d folders (unless not
    FOLDERS), its own folder, and the stand-ins."""
    for folder in ("bin", "apps", *((f"apache/{SITE}.d", f"apache/{SITE}-ssl.d") if folders else ())):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    for name, body in STAND_INS.items():
        (tmp_path / "bin" / name).write_text("#!/bin/sh\n" + body, encoding="utf-8")
        (tmp_path / "bin" / name).chmod(0o755)
    return tmp_path


def installer(tmp_path: Path, commands: str, *, www_groups: str = "www-data", configtest: str = "",
              folders: bool = True, **env: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Runs COMMANDS in bash with deploy/install.sh's settings and functions (not its main), for
    HOST and SITE, on the host of host(tmp_path, folders=FOLDERS) (its own files under etc/ there);
    and the calls the stand-ins logged. ENV: the stand-ins' settings (FAKE_...)."""
    host(tmp_path, folders=folders)
    script = INSTALL.read_text(encoding="utf-8")
    assert script.endswith("\nmain\n")
    functions = tmp_path / "install-functions.sh"
    functions.write_text(script[: -len("main\n")], encoding="utf-8")
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
           "TMPDIR": str(tmp_path), "CALLS": str(calls), "WWW_GROUPS": www_groups, "CONFIGTEST": configtest,
           "T": str(tmp_path), "FUNCTIONS": str(functions), "REPO": str(ROOT), **env}
    setup = ('source "$FUNCTIONS"\nAPACHE=$T/apache APPS=$T/apps PRODUCT=$T/apps/cisco-umb.toml '
             'CISCO_APPS=$T/bin/cisco-apps-update ETC=$T/etc CONFIG=$T/etc/config.toml\n'
             f'CODE=$REPO HOST={HOST} SITE={SITE}\n')
    result = subprocess.run([BASH, "-c", setup + commands], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=60)
    return result, [line.strip() for line in calls.read_text(encoding="utf-8").splitlines()]


def placed(text: str, host: str = HOST, site: str = SITE) -> str:
    """What place() writes from a file of deploy/: the example host svc.example.net becomes the host,
    and the sites' name svc (a word: svc.d/, svc-ssl.d...) the name of cisco-apps' sites. The host is
    held aside meanwhile, since it holds the sites' name."""
    held = text.replace("svc.example.net", "\0")
    return re.sub(r"\bsvc\b", site, held).replace("\0", host)


def for_host(path: Path) -> str:
    """A file of deploy/ as place() writes it for HOST and SITE."""
    return placed(path.read_text(encoding="utf-8"))


def test_place_writes_the_snippets_for_cisco_apps_host_and_sites():
    script = INSTALL.read_text(encoding="utf-8")
    # What placed() does is what these lines of install.sh do.
    assert "\nEXAMPLE_HOST_RE='svc\\.example\\.net' " in script and "\nEXAMPLE_SITE_RE='\\bsvc\\b' " in script
    assert ('    sed -e "s/$EXAMPLE_HOST_RE/\\n/g" -e "s/$EXAMPLE_SITE_RE/$SITE/g" -e "s/\\n/$HOST/g" "$file" > "$new"'
            in function(script, "place"))
    port_80, port_443 = for_host(PORT_80), for_host(PORT_443)
    assert f"/etc/apache2/{SITE}.d/cisco-umb.conf" in port_80 and f"http://{HOST}/umb/cuni" in port_80
    assert f'"https://{HOST}/umb$1"' in port_80
    assert f"/etc/apache2/{SITE}-ssl.d/cisco-umb-ssl.conf" in port_443 and f"https://{HOST}/umb" in port_443
    for text in (port_80, port_443):
        assert not re.search(r"\bsvc\b|example\.net", text), text
        assert set(re.findall(r"https?://([^/\s\"']+)", text)) == {HOST, "cisco-umb", "localhost"}, text
    # Every host the snippets name is the example's (or the backend's, cisco-umb, or localhost in a
    # comment), and every IP address a documentation one: a real host's is never written there.
    for path in (PORT_80, PORT_443):
        text = path.read_text(encoding="utf-8")
        assert set(re.findall(r"https?://([^/\s\"']+)", text)) == {"svc.example.net", "cisco-umb", "localhost"}
        for address in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
            assert address.startswith(("192.0.2.", "198.51.100.", "203.0.113.", "127.")), (path.name, address)


@needs_bash
def test_a_first_install_places_the_snippets_and_the_product_file_and_restarts_apache_once(tmp_path):
    result, calls = installer(tmp_path, "apache; register")
    assert result.returncode == 0, result.stderr
    assert calls == ["usermod -aG cisco-umb www-data", "apache2ctl configtest", "systemctl restart apache2",
                     "cisco-apps-update"]
    assert (tmp_path / SITE_80).read_text(encoding="utf-8") == for_host(PORT_80)
    assert f'"https://{HOST}/umb$1"' in for_host(PORT_80)
    assert (tmp_path / SITE_443).read_text(encoding="utf-8") == for_host(PORT_443)
    assert (tmp_path / "apps/cisco-umb.toml").read_bytes() == PRODUCT.read_bytes()
    for path in (SITE_80, SITE_443, "apps/cisco-umb.toml"):
        assert (tmp_path / path).stat().st_mode & 0o777 == 0o644, path
    # Again, www-data now in the group: nothing changed, Apache is left alone; the page is rebuilt.
    result, calls = installer(tmp_path, "apache; register", www_groups="www-data cisco-umb")
    assert result.returncode == 0, result.stderr
    assert calls == ["cisco-apps-update"]
    assert "Apache: nothing changed, not restarted" in result.stdout
    assert f"{tmp_path}/{SITE_80}: unchanged" in result.stdout  # as bash names it: $T/apache/...


@needs_bash
def test_apache_needs_the_folders_of_cisco_apps_sites(tmp_path):
    """The snippets go in the folders cisco-apps made for its sites: without them, nothing is written
    (a dry run says so and goes on)."""
    result, calls = installer(tmp_path, "apache; echo not reached", folders=False)
    assert result.returncode == 1 and "not reached" not in result.stdout and calls == []
    assert f"error: {tmp_path}/apache/{SITE}.d is not there: cisco-apps makes it (its deploy/install.sh)" in (
        result.stderr)
    result, calls = installer(tmp_path, "DRY_RUN=1; apache; echo reached", folders=False)
    assert result.returncode == 0 and result.stdout.endswith("reached\n"), result.stderr
    for folder in (f"{SITE}.d", f"{SITE}-ssl.d"):
        assert (f"WARNING: {tmp_path}/apache/{folder} is not there (cisco-apps makes it): without --dry-run, it "
                "stops here") in result.stderr
    assert calls == [] and not (tmp_path / SITE_80).exists()


@needs_bash
def test_a_failed_cisco_apps_update_is_a_warning(tmp_path):
    """The product file is written; a cisco-apps-update that fails does not stop Cisco UMB's install."""
    result, calls = installer(tmp_path, "register; echo DONE", FAKE_REBUILD="1")
    assert result.returncode == 0 and "DONE" in result.stdout, result.stderr
    assert calls == ["cisco-apps-update"]
    assert "WARNING: cisco-apps-update failed (above): the root page may not list Cisco UMB yet" in result.stderr
    assert (tmp_path / "apps/cisco-umb.toml").read_bytes() == PRODUCT.read_bytes()


@needs_bash
def test_snippets_apache_refuses_are_taken_back_and_apache_is_not_restarted(tmp_path):
    """On a host Cisco UMB shares, a failed configtest never leaves its snippets in place: the one it
    replaced comes back from its .bak, the new one is removed (an older .bak beside it stays one),
    and Apache keeps running as it was."""
    host(tmp_path)
    earlier = "# Cisco UMB's snippet of an earlier version\n"
    (tmp_path / SITE_80).write_text(earlier, encoding="utf-8")
    stale = tmp_path / f"{SITE_443}.bak"
    stale.write_text("# a copy of long ago\n", encoding="utf-8")
    # The admin says yes to the replacement; Apache refuses the result, then takes it without them.
    result, calls = installer(tmp_path, "ask() { return 0; }; apache; echo not reached",
                              www_groups="www-data cisco-umb", configtest="1 0")
    assert result.returncode == 1 and "not reached" not in result.stdout
    assert "error: Apache refused Cisco UMB's snippets: they were taken back, Apache was not restarted" in result.stderr
    assert calls == ["apache2ctl configtest", "apache2ctl configtest"]
    assert (tmp_path / SITE_80).read_text(encoding="utf-8") == earlier
    assert not (tmp_path / SITE_443).exists()
    assert stale.read_text(encoding="utf-8") == "# a copy of long ago\n"


@needs_bash
def test_www_datas_new_group_alone_restarts_apache_after_its_configtest(tmp_path):
    host(tmp_path)
    (tmp_path / SITE_80).write_text(for_host(PORT_80), encoding="utf-8")
    (tmp_path / SITE_443).write_text(for_host(PORT_443), encoding="utf-8")
    result, calls = installer(tmp_path, "apache")
    assert result.returncode == 0, result.stderr
    assert calls == ["usermod -aG cisco-umb www-data", "apache2ctl configtest", "systemctl restart apache2"]
    # An Apache that refuses its configuration for another reason: nothing to take back, no restart.
    result, calls = installer(tmp_path, "apache", configtest="1")
    assert result.returncode == 1
    assert "error: Apache refuses its configuration (not Cisco UMB's snippets: unchanged)" in result.stderr
    assert "Apache was not restarted" in result.stderr
    assert calls == ["usermod -aG cisco-umb www-data", "apache2ctl configtest"]
    assert (tmp_path / SITE_80).read_text(encoding="utf-8") == for_host(PORT_80)
    assert (tmp_path / SITE_443).read_text(encoding="utf-8") == for_host(PORT_443)


# ----- cisco-apps, and the host's name: checked before anything is changed ---------------------------


@needs_bash
def test_without_cisco_apps_the_installer_stops_before_any_change(tmp_path):
    result, _ = installer(tmp_path, "CISCO_APPS=$T/none; cisco_apps; echo SITE=$SITE")
    assert result.returncode == 1 and "SITE=" not in result.stdout
    assert result.stderr.strip().endswith('error: cisco-apps is not installed: install or upgrade cisco-apps to '
                                          'level 3 (its README.md, "Install on Debian 13", "Upgrade")')
    # A dry run says so and goes on: the sites are then taken as the host's first label (find_host).
    result, _ = installer(tmp_path, 'CISCO_APPS=$T/none DRY_RUN=1 SITE=""; cisco_apps; echo "SITE=$SITE."')
    assert result.returncode == 0, result.stderr
    assert f"WARNING: {tmp_path}/none is not there: install or upgrade cisco-apps to level 3" in result.stderr
    assert "without --dry-run: it stops here" in result.stdout and "SITE=." in result.stdout


@needs_bash
def test_an_older_cisco_apps_must_be_upgraded_first(tmp_path):
    """Level 2 (cisco-apps 0.2.x) has no git for Cisco UMB: the installer stops before any change."""
    result, calls = installer(tmp_path, "cisco_apps; echo SITE=$SITE", FAKE_LEVEL="2")
    assert result.returncode == 1 and "SITE=" not in result.stdout
    assert result.stderr.strip().endswith(
        "error: Cisco UMB needs cisco-apps level 3 or later, not cisco-apps 0.3.0 (level 2): install or upgrade "
        'cisco-apps to level 3 (its README.md, "Install on Debian 13", "Upgrade")')
    assert calls == ["cisco-apps-update --version", "cisco-apps-update --require 3"]
    result, _ = installer(tmp_path, 'DRY_RUN=1 SITE=""; cisco_apps; echo "SITE=$SITE."', FAKE_LEVEL="2")
    assert result.returncode == 0, result.stderr
    assert "WARNING: Cisco UMB needs cisco-apps level 3 or later, not cisco-apps 0.3.0 (level 2)" in result.stderr
    assert "without --dry-run: it stops here" in result.stdout and f"SITE={SITE}." in result.stdout


@needs_bash
def test_the_sites_name_and_the_host_come_from_cisco_apps(tmp_path):
    result, calls = installer(tmp_path, 'SITE=""; cisco_apps; echo "SITE=$SITE APPS_HOST=$APPS_HOST."',
                              FAKE_SITE="uc-svc", FAKE_HOST="UC-SVC.Example.ORG", FAKE_LEVEL="4")
    assert result.returncode == 0, result.stderr
    assert "SITE=uc-svc APPS_HOST=uc-svc.example.org." in result.stdout
    assert "cisco-apps 0.3.0 (level 4): installed" in result.stdout  # a later level does too
    assert "its sites: uc-svc (port 80) and uc-svc-ssl (port 443), for uc-svc.example.org" in result.stdout
    assert "cisco-apps-update --require 3" in calls and "cisco-apps-update" not in calls  # nothing rebuilt yet
    for bad in ("", "Bad Site", "svc/../x", "-svc"):
        result, _ = installer(tmp_path, 'SITE=""; cisco_apps; echo SITE=$SITE', FAKE_SITE=bad)
        assert result.returncode == 1 and "SITE=" not in result.stdout, bad
        assert "cisco-apps-update --site names no site" in result.stderr, bad


def find(tmp_path: Path, given: str = "", *, dry_run: str = "0", **env: str):
    """cisco_apps, then find_host, for --host GIVEN (no terminal: never asked)."""
    return installer(tmp_path, f'HOST={shlex.quote(given)} SITE="" DRY_RUN={dry_run}; cisco_apps; find_host; '
                               'echo "HOST=$HOST SITE=$SITE."', **env)[0]


def bootstrap(tmp_path: Path, url: str) -> str:
    """An earlier install's bootstrap file, its web.admin_base_url set to URL; its text."""
    text = bootstrap_part().replace("https://svc.example.net/umb", url)
    assert f'admin_base_url = "{url}"' in text
    (tmp_path / "etc").mkdir(exist_ok=True)
    (tmp_path / "etc" / "config.toml").write_bytes(text.encode("utf-8"))
    return text


@needs_bash
def test_the_host_is_the_bootstrap_files_once_installed_in_lower_case(tmp_path):
    kept = bootstrap(tmp_path, "https://Voice.Example.TEST/umb")
    for given in ("", HOST, "VOICE.example.test"):
        result = find(tmp_path, given)
        assert result.returncode == 0, (given, result.stderr)
        assert f"HOST={HOST} SITE={SITE}." in result.stdout, given
        assert f"{HOST} (web.admin_base_url in {tmp_path}/etc/config.toml)" in result.stdout
        assert "WARNING" not in result.stderr
    # Another name is refused, before any change: Apache's snippets would no longer match the config page.
    result = find(tmp_path, "Other.Example.TEST")
    assert result.returncode == 1 and "HOST=" not in result.stdout
    assert (f"error: Cisco UMB is installed for {HOST} (web.admin_base_url in {tmp_path}/etc/config.toml), "
            "not other.example.test: to move it, edit web.admin_base_url there first") in result.stderr
    assert find(tmp_path, "other.example.test", dry_run="1").returncode == 1  # a dry run too
    assert (tmp_path / "etc" / "config.toml").read_text(encoding="utf-8") == kept


@needs_bash
def test_a_new_install_takes_host_or_cisco_apps_host_in_lower_case(tmp_path):
    result = find(tmp_path)  # no bootstrap file, no --host: cisco-apps' host, without asking
    assert result.returncode == 0, result.stderr
    assert f"HOST={HOST} SITE={SITE}." in result.stdout and "WARNING" not in result.stderr
    assert f"https://{HOST}/umb/ (the config page; http://{HOST}/umb/ redirects there)" in result.stdout
    assert f"http://{HOST}/umb/hook/<service> and http://{HOST}/umb/cuni (Stalwart, Unity Connection)" in result.stdout
    # Another name than cisco-apps' host: its sites must answer for it too (a ServerAlias): a warning only.
    result = find(tmp_path, "Voicemail.Example.ORG")
    assert result.returncode == 0, result.stderr
    assert f"HOST=voicemail.example.org SITE={SITE}." in result.stdout
    assert (f"WARNING: cisco-apps' sites {SITE} and {SITE}-ssl are for {HOST}, Cisco UMB's addresses for "
            "voicemail.example.org: a ServerAlias of theirs must name voicemail.example.org") in result.stderr


@needs_bash
def test_a_host_name_that_cannot_be_used_is_refused(tmp_path):
    for bad in ("voice", "voice_1.example.test", "voice.example.test.", "-voice.example.test",
                "voice.example.test/umb", "voice.example.test&x"):
        result = find(tmp_path, bad)
        assert result.returncode == 1 and "HOST=" not in result.stdout, bad
        assert "error: not a full host name: '" in result.stderr, bad
    bootstrap(tmp_path, "https://voice_1.example.test/umb")  # the bootstrap file's is checked too
    result = find(tmp_path)
    assert result.returncode == 1 and "not a full host name: 'voice_1.example.test'" in result.stderr


@needs_bash
def test_a_dry_run_without_cisco_apps_takes_the_hosts_first_label_as_the_sites_name(tmp_path):
    result, _ = installer(tmp_path, 'CISCO_APPS=$T/none HOST=UMB.Example.Org SITE="" DRY_RUN=1; cisco_apps; '
                                    'find_host; echo "HOST=$HOST SITE=$SITE."')
    assert result.returncode == 0, result.stderr
    assert "HOST=umb.example.org SITE=umb." in result.stdout
    assert "cisco-apps' sites taken as umb and umb-ssl (the host's first label) for this dry run" in result.stdout


@needs_bash
def test_a_dry_run_goes_on_past_an_earlier_installs_git_clone(tmp_path):
    """A dry run says what each step would do: a git clone in /opt/cisco-umb/src does not stop it.
    Without --dry-run (and without a terminal), the default answer stops before anything is copied."""
    (tmp_path / "opt" / "src" / ".git").mkdir(parents=True)
    code = "PREFIX=$T/opt SRC=$T/opt/src CHECKOUT=$REPO FROM=copy\n"
    result, _ = installer(tmp_path, code + "DRY_RUN=1; copy_code; echo reached")
    assert result.returncode == 0, result.stderr
    assert "is a git clone (an earlier install)" in result.stderr
    assert "without --dry-run: asks whether to replace it" in result.stdout
    assert "would copy" in result.stdout and result.stdout.endswith("reached\n")
    assert not (tmp_path / "opt" / "src.new").exists()
    result, _ = installer(tmp_path, code + "copy_code; echo not reached")
    assert result.returncode == 1 and "not reached" not in result.stdout
    assert "error: stopped: update that clone" in result.stderr
    assert not (tmp_path / "opt" / "src.new").exists() and (tmp_path / "opt" / "src" / ".git").is_dir()


def test_the_code_comes_from_the_public_repository():
    """README.md, "Install on Debian 13": git clone of the public repository into /opt/cisco-umb/src, then
    its deploy/install.sh. Run alone (outside a copy of the repository), the installer clones it too."""
    lines = INSTALL.read_text(encoding="utf-8").split("\n")
    assert 'REPO_URL="https://github.com/darkponay/cisco-umb.git"' in lines
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for command in ("git clone https://github.com/darkponay/cisco-umb.git /opt/cisco-umb/src",
                    "bash /opt/cisco-umb/src/deploy/install.sh --dry-run", "git -C /opt/cisco-umb/src pull --ff-only"):
        assert command in readme, command
    assert "apt-get" not in readme  # cisco-apps installs git, and every other package


@needs_bash
def test_run_from_its_clone_the_installer_uses_the_code_where_it_is(tmp_path):
    """bash /opt/cisco-umb/src/deploy/install.sh: the clone is the code, never copied onto itself (it
    would lose its .git), however its path is written; a copy there is told how to become a clone."""
    (tmp_path / "opt" / "src" / ".git").mkdir(parents=True)
    code = "PREFIX=$T/opt SRC=$T/opt/src CHECKOUT=$T/opt/./src FROM=copy\n"
    result, _ = installer(tmp_path, code + "copy_code; echo reached")
    assert result.returncode == 0 and result.stdout.endswith("reached\n"), result.stderr
    assert f"running from {tmp_path}/opt/src: the code is already there" in result.stdout
    assert f"to upgrade it: git -C {tmp_path}/opt/src pull --ff-only, then this script again" in result.stdout
    assert "would run" not in result.stdout and not (tmp_path / "opt" / "src.new").exists()
    (tmp_path / "opt" / "src" / ".git").rmdir()
    result, _ = installer(tmp_path, code + "copy_code; echo reached")
    assert result.returncode == 0 and result.stdout.endswith("reached\n"), result.stderr
    assert f"{tmp_path}/opt/src is a copy, not a git clone: to upgrade from GitHub, move it aside and clone" in (
        result.stdout)


@needs_bash
def test_a_clone_never_replaces_an_earlier_installs_copy(tmp_path):
    """Run alone, the installer clones into /opt/cisco-umb/src: an earlier install's copy there stops
    it (a dry run says so and goes on), with what to do."""
    (tmp_path / "opt" / "src").mkdir(parents=True)
    code = "PREFIX=$T/opt SRC=$T/opt/src FROM=clone\n"
    result, _ = installer(tmp_path, code + "copy_code; echo not reached")
    assert result.returncode == 1 and "not reached" not in result.stdout
    assert (f'error: {tmp_path}/opt/src is there but is not a git clone: move it aside and clone (README.md, '
            '"Upgrade an existing install")') in result.stderr
    result, _ = installer(tmp_path, code + "DRY_RUN=1; copy_code; echo reached")
    assert result.returncode == 0 and result.stdout.endswith("reached\n"), result.stderr
    assert "is there but is not a git clone: without --dry-run, it stops here" in result.stderr
    assert "would run" not in result.stdout


# ----- the dry run, on this host ------------------------------------------------------------

GIVEN_HOST = "svc.example.net"  # the dry run's --host: the example host of deploy/apache/*.conf
# What a first install writes, and only that: Cisco UMB's own folders, its command's link and its
# unit; its two snippets in the sites' .d folders and its product file (cisco-apps' contract). The
# sites are the example's here (svc, svc-ssl): see sites_here() for another host.
OWN_FOLDERS = ("/opt/cisco-umb", "/etc/cisco-umb", "/var/lib/cisco-umb")
OWN_FILES = ("/usr/local/bin/cisco-umb", "/etc/systemd/system/cisco-umb.service",
             "/etc/apache2/svc.d/cisco-umb.conf", "/etc/apache2/svc-ssl.d/cisco-umb-ssl.conf",
             "/etc/cisco-apps.d/cisco-umb.toml")
APPS_UPDATE = "/usr/local/sbin/cisco-apps-update"
# The commands of a first install, in their order ($TMP: the installer's own temporary folder;
# $CHECKOUT: the copy of the repository it runs from).
FIRST_INSTALL = [
    ["useradd", "--system", "--user-group", "--home-dir", "/var/lib/cisco-umb", "--no-create-home",
     "--shell", "/usr/sbin/nologin", "cisco-umb"],
    ["install", "-d", "-m", "755", "/opt/cisco-umb"],
    ["rm", "-rf", "/opt/cisco-umb/src.new"],
    ["install", "-d", "-m", "755", "/opt/cisco-umb/src.new"],
    ["chmod", "-R", "u=rwX,go=rX", "/opt/cisco-umb/src.new"],
    ["mv", "/opt/cisco-umb/src.new", "/opt/cisco-umb/src"],
    ["rm", "-rf", "/opt/cisco-umb/src.old"],
    ["python3", "-m", "venv", "/opt/cisco-umb/venv"],
    ["rm", "-rf", "/opt/cisco-umb/src/build"],
    ["/opt/cisco-umb/venv/bin/pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade",
     "/opt/cisco-umb/src"],
    ["ln", "-sfn", "/opt/cisco-umb/venv/bin/cisco-umb", "/usr/local/bin/cisco-umb"],
    ["install", "-d", "-m", "700", "-o", "cisco-umb", "-g", "cisco-umb", "/var/lib/cisco-umb"],
    ["install", "-d", "-m", "755", "/etc/cisco-umb"],
    ["install", "-m", "640", "-o", "root", "-g", "cisco-umb", "$TMP/config.toml", "/etc/cisco-umb/config.toml"],
    ["install", "-m", "644", "$CHECKOUT/deploy/systemd/cisco-umb.service", "/etc/systemd/system/cisco-umb.service"],
    ["systemctl", "daemon-reload"],
    ["systemctl", "enable", "cisco-umb"],
    ["systemctl", "restart", "cisco-umb"],
    ["usermod", "-aG", "cisco-umb", "www-data"],
    ["install", "-m", "644", "$TMP/cisco-umb.conf", "/etc/apache2/svc.d/cisco-umb.conf"],
    ["install", "-m", "644", "$TMP/cisco-umb-ssl.conf", "/etc/apache2/svc-ssl.d/cisco-umb-ssl.conf"],
    ["apache2ctl", "configtest"],
    ["systemctl", "restart", "apache2"],
    ["install", "-m", "644", "$TMP/cisco-umb.toml", "/etc/cisco-apps.d/cisco-umb.toml"],
    [APPS_UPDATE],
    ["runuser", "-u", "cisco-umb", "--", "/opt/cisco-umb/venv/bin/cisco-umb", "-c", "/etc/cisco-umb/config.toml",
     "setup-code", "--if-needed"],
]


def installed_here() -> list[str]:
    """What of Cisco UMB this host already has (its user, folders and files)."""
    import pwd

    try:
        found = [f"user {pwd.getpwnam('cisco-umb').pw_name}"]
    except KeyError:
        found = []
    return found + [path for path in (*OWN_FOLDERS, *OWN_FILES) if os.path.lexists(path)]


def sites_here() -> str:
    """The name of cisco-apps' sites on this host (cisco-apps-update --site); without cisco-apps, the
    one a dry run takes: the first label of the host it is given (GIVEN_HOST)."""
    if os.access(APPS_UPDATE, os.X_OK):
        return subprocess.run([APPS_UPDATE, "--site"], capture_output=True, text=True, timeout=30).stdout.strip()
    return GIVEN_HOST.split(".", 1)[0]


@needs_bash
@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="a dry run by a user who is not root")
def test_a_dry_run_on_this_host_changes_nothing_and_names_only_cisco_umbs_paths(tmp_path):
    """bash deploy/install.sh --dry-run, for real, from this copy of the repository, by an unprivileged
    user: each step of a first install says what it would do, as the commands it would run, and no
    path but Cisco UMB's own, its two snippets, its product file and cisco-apps' command (and the
    copy it runs from, and its temporary folder) is ever named. Its output is printed (pytest -rP)."""
    if installed_here():
        pytest.skip(f"Cisco UMB is installed here: {', '.join(installed_here())}")
    result = subprocess.run([BASH, str(INSTALL), "--dry-run", "--host", GIVEN_HOST], cwd=tmp_path,
                            env={**os.environ, "TMPDIR": str(tmp_path)}, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
    print(result.stdout)
    assert result.returncode == 0
    assert list(tmp_path.iterdir()) == []  # its temporary folder is gone too
    lines = result.stdout.splitlines()
    temporary = re.compile(rf"^{re.escape(str(tmp_path))}/tmp\.\w+")
    checkout = str(ROOT)

    def named(arg: str) -> str:
        arg = temporary.sub("$TMP", arg)
        return "$CHECKOUT" + arg[len(checkout):] if arg == checkout or arg.startswith(checkout + "/") else arg

    def here(arg: str) -> str:  # in the folders of this host's sites
        return re.sub(r"^/etc/apache2/svc(?=(-ssl)?\.d/)", f"/etc/apache2/{sites_here()}", arg)

    own_files = tuple(here(path) for path in OWN_FILES)
    commands = [[named(arg) for arg in shlex.split(line.split("would run:", 1)[1])]
                for line in lines if line.startswith("    would run:")]
    assert commands == [[here(arg) for arg in command] for command in FIRST_INSTALL]
    if not os.access(APPS_UPDATE, os.X_OK):
        assert (f'WARNING: {APPS_UPDATE} is not there: install or upgrade cisco-apps to level 3 (its README.md, '
                '"Install on Debian 13", "Upgrade")') in lines
        assert "    without --dry-run: it stops here" in lines
        assert "    cisco-apps' sites taken as svc and svc-ssl (the host's first label) for this dry run" in lines
    assert f"    {own_files[2]}: written" in lines and f"    {own_files[3]}: written" in lines
    assert f"    {own_files[4]}: written" in lines
    assert f"    would copy {checkout} to /opt/cisco-umb/src.new with tar" in lines
    # No other path: every absolute path of the output is one of these (the sites' folders: when they
    # are missing, a dry run says so).
    folders = tuple(path.rsplit("/", 1)[0] for path in own_files[2:4])
    allowed = (*own_files, *folders, APPS_UPDATE, "/usr/sbin/nologin")
    for line in lines:
        for path in re.findall(r"(?<![\w.:/~$-])/[^\s'\"(),;]*", line):
            path = named(path.rstrip(":."))
            assert (path in allowed or path.startswith(("$TMP", "$CHECKOUT"))
                    or any(path == f or path.startswith(f + "/") for f in OWN_FOLDERS)), (path, line)


# ----- the Apache snippets and the product file -------------------------------------------


def directives(path: Path) -> list[str]:
    """The snippet's lines without comments and blank lines, stripped."""
    lines = (line.strip() for line in path.read_text(encoding="utf-8").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def test_both_snippets_unset_cisco_umbs_https_marker_before_any_other_directive():
    for path in (PORT_80, PORT_443):
        assert directives(path)[0] == "RequestHeader unset X-Cisco-Umb-Https early", path.name
        assert "\r\n" not in path.read_text(encoding="utf-8"), path.name


def test_only_the_https_snippet_says_a_request_came_over_https():
    assert [line for line in directives(PORT_80) if "X-Cisco-Umb-Https" in line] == [
        "RequestHeader unset X-Cisco-Umb-Https early"]
    conf = PORT_443.read_text(encoding="utf-8")
    location = re.search(r"^<Location /umb/>\n(.*?)^</Location>\n", conf, re.M | re.S)
    assert location and 'RequestHeader set X-Cisco-Umb-Https "1"' in location.group(1)
    assert conf.count("RequestHeader set ") == 1
    assert "Pdm" not in conf + PORT_80.read_text(encoding="utf-8")  # Cisco PDM's marker is its own


def test_port_80_proxies_only_the_hook_and_cuni_and_sends_the_rest_to_https():
    lines = directives(PORT_80)
    assert [line.split()[1:3] for line in lines if line.startswith("ProxyPass ")] == [
        ["/umb/hook/", '"unix:/run/cisco-umb/http.sock|http://cisco-umb/hook/"'],
        ["/umb/cuni", '"unix:/run/cisco-umb/http.sock|http://cisco-umb/cuni"'],
    ]
    assert [line.split()[1:] for line in lines if line.startswith("ProxyPassReverse ")] == [
        ["/umb/hook/", "http://cisco-umb/hook/"], ["/umb/cuni", "http://cisco-umb/cuni"]]
    (redirect,) = [line for line in lines if line.startswith("RedirectMatch")]
    status, pattern, target = re.fullmatch(r'RedirectMatch (\d+) "([^"]+)" "([^"]+)"', redirect).groups()
    assert status == "301" and target == "https://svc.example.net/umb$1"
    redirected = re.compile(pattern)
    for path in ("/umb", "/umb/", "/umb/login", "/umb/setup", "/umb/static/cisco-umb.css", "/umb/hookx",
                 "/umb/hooks/a", "/umb/cunix", "/umb/x/hook/", "/umb/x/cuni"):
        assert redirected.search(path), path
    assert redirected.search("/umb/login").group(1) == "/login"  # the same path, over HTTPS
    for path in ("/umb/hook/", "/umb/hook/example", "/umb/hook", "/umb/cuni", "/umb/cuni/", "/umbx", "/pdm/", "/"):
        assert not redirected.search(path), path


def test_the_backend_has_a_host_name_of_its_own():
    # Apache shares one socket between ProxyPass lines whose URL after "unix:...|" is the same: with
    # another application of the host proxying to http://localhost/ too, one of them answers for both
    # (seen on a real host).
    for path in (PORT_80, PORT_443):
        for line in directives(path):
            if line.startswith(("ProxyPass ", "ProxyPassReverse ")) and "!" not in line.split()[2:3]:
                assert "//cisco-umb/" in line and "localhost" not in line, line


def test_the_https_snippet_sends_umb_to_the_config_page():
    lines = directives(PORT_443)
    assert [line.split()[1:3] for line in lines if line.startswith("ProxyPass ")] == [
        ["/umb/static/cucm/", "!"], ["/umb/", '"unix:/run/cisco-umb/http.sock|http://cisco-umb/ui/"']]
    assert [line.split()[1:] for line in lines if line.startswith("ProxyPassReverse ")] == [
        ["/umb/", "http://cisco-umb/ui/"]]
    assert 'RedirectMatch 301 "^/umb$" "/umb/"' in lines


def test_apache_serves_cisco_apps_copy_of_cucms_images_where_the_pages_name_them():
    """cisco-apps' README.md, "For applications", item 5: CUCM's images at Cisco UMB's own address,
    from cisco-apps' folder, before Cisco UMB's ProxyPass (they never reach Cisco UMB)."""
    ssl = directives(PORT_443)
    alias = "Alias /umb/static/cucm/ /var/www/cisco-apps/cucm/"
    assert ssl.count("ProxyPass /umb/static/cucm/ !") == 1 and ssl.count(alias) == 1
    proxy = next(i for i, line in enumerate(ssl) if re.match(r"ProxyPass +/umb/ ", line))
    assert ssl.index("ProxyPass /umb/static/cucm/ !") < proxy and ssl.index(alias) < proxy
    location = ssl[ssl.index("<Location /umb/static/cucm/>"):]
    location = location[:location.index("</Location>")]
    assert 'Header always set X-Content-Type-Options "nosniff"' in location
    assert 'Header set Cache-Control "max-age=86400"' in location
    # The pages name them next to the stylesheet (cucm/<file>) and under the config page's address: the
    # Alias's path, for the bootstrap file's web.admin_base_url.
    base = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))["web"]["admin_base_url"]
    assert urlsplit(base).path + "/static/cucm/" == "/umb/static/cucm/"
    assert urljoin(f"{base}/static/cisco-umb.css?v=0123456789ab", "cucm/Save24.gif") == (
        "https://svc.example.net/umb/static/cucm/Save24.gif")
    assert "/umb/static/cucm/" not in directives(PORT_80)  # port 80 sends /umb/... to HTTPS


def test_no_variant_on_a_site_of_its_own_is_left():
    """Cisco UMB lives in cisco-apps' sites only: no VirtualHost of its own to set up by hand."""
    for path in (PORT_80, PORT_443, INSTALL, ROOT / "README.md"):
        text = path.read_text(encoding="utf-8")
        assert "site of its own" not in text and "name of its own" not in text, path.name
        assert "voicemail.example.net" not in text, path.name
    for path in (PORT_80, PORT_443):
        assert not [line for line in directives(path) if "VirtualHost" in line], path.name


def test_the_product_file_is_a_comment_only():
    """cisco-apps has Cisco UMB's preset (its share/products/cisco-umb.toml: the name, the url and the
    notice): the product file only says Cisco UMB is installed. Any key would be checked by cisco-apps,
    and logo or favicon refused with a warning (the images are cisco-apps' own)."""
    raw = PRODUCT.read_bytes()
    assert raw.endswith(b"\n") and b"\r" not in raw
    text = raw.decode("utf-8")
    assert tomllib.loads(text) == {}
    assert all(line.startswith("# ") for line in text.splitlines())
    assert "Written by Cisco UMB's deploy/install.sh" in text
    assert re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,62})\.toml", PRODUCT.name)  # cisco-apps' FILE_RE


# ----- CUCM's images: the ones the pages use, all of them cisco-apps' -------------------------------------

IMAGE_RE = r"[\w.-]+\.(?:gif|jpe?g|png|ico|svg)\b"


def page_files() -> list[Path]:
    """What the pages are made of: the templates, the stylesheet and the script, and the web code
    (theme.py, the list itself, aside)."""
    return [*(WEB / "templates").rglob("*.html"), *(WEB / "static").iterdir(),
            *(path for path in WEB.rglob("*.py") if path.name != "theme.py")]


def referenced_images() -> set[str]:
    """Every image the pages name, however it is written: cucm/<name> ({{ base }}/static/cucm/<name> in
    the templates, url("cucm/<name>") in the stylesheet, quoted or not)."""
    names = set()
    for path in page_files():
        names |= set(re.findall(rf"\bcucm/({IMAGE_RE})", path.read_text(encoding="utf-8")))
    return names


def test_referenced_images_finds_an_image_however_it_is_written():
    sheet = (WEB / "static" / "cisco-umb.css").read_text(encoding="utf-8")
    assert 'url("cucm/Save24.gif")' in sheet and "url('cucm/" not in sheet and "url(cucm/" not in sheet
    for written in ("url('cucm/New.gif')", "url(cucm/New.gif)", 'src="{{ base }}/static/cucm/New.gif"'):
        assert re.findall(rf"\bcucm/({IMAGE_RE})", written) == ["New.gif"], written


def test_the_pages_use_exactly_the_images_theme_lists():
    assert referenced_images() == theme.IMAGES
    # No image another way (another folder, another host): CUCM's are all under static/cucm/.
    for path in [*(WEB / "templates").rglob("*.html"), *(WEB / "static").iterdir()]:
        text = re.sub(r"/\*.*?\*/|\{#.*?#\}", "", path.read_text(encoding="utf-8"), flags=re.S)  # not comments
        found = re.findall(r"[\w./-]+\.(?:gif|jpe?g|png|ico|svg)\b", text)
        assert all(re.fullmatch(r"(/static/)?cucm/[\w.-]+", name) for name in found), (path.name, found)


def test_every_image_the_pages_use_is_one_cisco_apps_provides_at_the_required_level():
    lines = INSTALL.read_text(encoding="utf-8").split("\n")
    level = int(next(line for line in lines if line.startswith("CISCO_APPS_LEVEL=")).split("=", 1)[1])
    assert theme.IMAGES <= CISCO_APPS_IMAGES[level], sorted(theme.IMAGES - CISCO_APPS_IMAGES[level])
    assert len(CISCO_APPS_IMAGES[1]) == 25 and "ciscologo.gif" not in theme.IMAGES  # the root page's: cisco-apps'
