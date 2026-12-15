# Cisco UMB

Cisco UMB (Cisco Unified Messaging Bridge): Single Inbox for Cisco Unity Connection with Stalwart mail servers.

Cisco UMB reproduces the part of the Cisco Unity Connection + Exchange integration
that does not need Exchange, on Stalwart v1.0 Community and later: each user's
voice messages appear in their Stalwart mailbox, and what they do there (read,
delete, restore) goes back to Unity Connection, which drives the lamp. Unity
Connection cannot talk to Stalwart directly, so Cisco UMB sits between them. It
serves several Stalwart servers (one Unified Messaging service each), and its
admins, the CUCM accounts that CUCM's access control groups make admins, manage
it on a config page, logging in with their CUCM account, as with Cisco PDM.

```
CUCM ── SIP ── Unity Connection ── CUMI, CUPI, CUNI ── Cisco UMB ── JMAP ── Stalwart
                 (MWI lamp)                                ▲
                                                           └── MTA hook (email to voicemail)
```

CUCM is not touched and Unity Connection only gains one service account. Unity
Connection stays the owner of the voicemail and still drives the lamp.

> Status: phase 1 of the native version. Cisco PDM's core is done and tested,
> but not installed anywhere yet: the admins' login with their CUCM account, the
> config page (System > CUCM Settings, System > Configuration Site Access,
> System > Administrators, Help), the setup wizard, the command line and the
> installer (`deploy/install.sh`: only its `--dry-run` has run on a real server).
> Being done: Unity Connection, the Stalwart servers, the synchronization, the
> MTA hook, CUNI and the Unified Messaging pages. Until then the bridge runs as
> the `cuc-bridge` Docker container on a mail server, for one Stalwart server, from
> `src/ciscoumb/bridge/` (see `docs/DEPLOY.md`). That bridge was tested on the
> real servers (Unity Connection 15, Stalwart) for one user, except restoring an
> email from Trash and following what Outlook does to an email it moves; the rest
> of Unity Connection's behaviour was tested only against a fake written from
> Cisco's documents (`docs/NOT-TESTED.md` lists each assumption and how to check it).

## How it decides what a mailbox shows

This is what the bridge does today; the native version keeps it as it is.

- A voicemail appears in the user's inbox as an email with a WAV attachment,
  tagged `$voicemail`, from the service's voicemail address.
- Heard on the phone, the email becomes read. Read in mail, the message becomes
  read on Unity Connection, which turns the lamp off. Marking it unread lights it again.
  Read in mail reaches the lamp within 10 seconds; a new voicemail takes up to a
  minute, or a moment with CUNI.
- Deleted on either side, it is deleted on the other, softly: Trash in Stalwart,
  Deleted Items on Unity Connection. Cisco UMB never hard-deletes anything. A
  delete on the phone is acted on after a second listing agrees.
- Restored from Trash in mail (any folder but Trash counts), the message is
  undeleted and the email's read state wins, so an unread email lights the lamp
  again. Once Unity Connection has purged the message, the email just stays. The
  undelete call is not in Cisco's guide, so an upgrade could change it.
- Secure messages, and any message not plainly marked Normal, arrive as a decoy
  without audio, as with Exchange. A transcript is added if it exists when the
  message is imported (not one that arrives later).
- **Classic Outlook replaces an email when it moves it.** The new one has another
  id and loses `$voicemail`, but keeps its headers. Cisco UMB finds it by its
  sender and `X-CUC-Message-Id`, follows it and puts the keyword back. This needs
  Stalwart's search to be on; without it, a move in Outlook counts as a permanent
  delete.
- Dispatch messages are skipped: they belong to whoever accepts them.
- **Email to voicemail**: a WAV mailed to `voicemail+1002@example.com`, or a reply
  to a colleague's voicemail, is delivered to extension 1002 as a voice message.
  Only an authenticated sender of the service's Stalwart server can do it.
- **Losing the database is safe**: it is rebuilt from `$voicemail`, the sender and
  `X-CUC-Message-Id`, without duplicates and without losing a voicemail. For what
  happened meanwhile, read wins and a delete in mail wins; an email permanently
  deleted meanwhile comes back.

Not included: ViewMail for Outlook, TTS of email, and meetings or contacts by
phone. Those need Exchange, Office 365 or Google (`docs/RESEARCH.md`).

## Install on Debian 13 (behind Apache)

Install cisco-apps first, at level 3 or later
(`https://github.com/darkponay/cisco-apps`, its README.md, "Install on Debian
13"): it installs every Debian package Cisco UMB needs (git, Python, Apache and
its modules, curl, sudo), the host's two sites and CUCM's images, which Cisco UMB
uses and never changes. Cisco UMB is optional, and independent of Cisco PDM and
Cisco PRC: install it or not, before or after them. Create Cisco UMB's CUCM
account too (see "CUCM setup" below): the setup wizard tests it. Then, as root
(`su -` or `sudo -i` first if you log in with another account), from the public
repository, `https://github.com/darkponay/cisco-umb` (branch `main`):

```bash
git clone https://github.com/darkponay/cisco-umb.git /opt/cisco-umb/src
bash /opt/cisco-umb/src/deploy/install.sh --dry-run   # what it would do; nothing is changed
bash /opt/cisco-umb/src/deploy/install.sh
```

The installer takes the service's host name from cisco-apps
(`cisco-apps-update --host`), else asks for it (or `--host svc.example.net`).
It checks that name before it changes anything: once Cisco UMB is installed, it
is the one of the config page (`web.admin_base_url` in
`/etc/cisco-umb/config.toml`), and another `--host` is refused. Then it:

1. checks that cisco-apps (level 3) is there (`cisco-apps-update --require 3`),
   and stops before any change if it is not ("install or upgrade cisco-apps to
   level 3"); it installs no Debian package itself;
2. creates the system user `cisco-umb`;
3. uses the code where it is, in the clone `/opt/cisco-umb/src` (run from a copy
   of the repository elsewhere, `bash path/to/cisco-umb/deploy/install.sh`, it
   copies that copy there instead, owned by root), installs it in
   `/opt/cisco-umb/venv`, and links `/usr/local/bin/cisco-umb`;
4. creates `/var/lib/cisco-umb` (mode 700, owned by `cisco-umb`), the database's
   folder;
5. writes `/etc/cisco-umb/config.toml`, the bootstrap file (see "Configuration
   and secrets"), for that host name. One that is already there is never
   overwritten;
6. installs the systemd unit `cisco-umb.service`, enables it and (re)starts it;
7. Apache: adds `www-data` to the `cisco-umb` group and Cisco UMB's two snippets
   (`/etc/apache2/<site>.d/cisco-umb.conf` and
   `/etc/apache2/<site>-ssl.d/cisco-umb-ssl.conf`, where `<site>` is the site
   cisco-apps made, `cisco-apps-update --site`: `svc` for `svc.example.net`; it
   stops if these folders are missing), and restarts Apache only when they or the
   group changed, after `apache2ctl configtest` (if Apache refuses them, they are
   taken back, the replaced ones from their `.bak`, and Apache is not restarted);
   then writes the product file `/etc/cisco-apps.d/cisco-umb.toml` (a comment only:
   cisco-apps has Cisco UMB's name, link and notice) and runs `cisco-apps-update`,
   which lists Cisco UMB on the host's root page;
8. prints a one-time setup code and the address of the setup wizard.

A file already there that differs from Cisco UMB's is shown, and replaced (kept
as `.bak`) only if you say so; without a terminal, it is kept as it is. Cisco
PDM's, Cisco PRC's and cisco-apps' files are never changed. No secret file at any
point: the passwords and every other setting are set on the config page.

### First setup: the setup wizard

Until CUCM is set up (its address, Cisco UMB's account and its password), the
service runs in setup mode: no CUCM read, `/health` says `"ready": false` and
`"setup_mode": true`, and every page of the config page leads to its setup wizard,
`https://svc.example.net/umb/setup`. Open it at exactly that address
(the one the installer prints); opened by IP address or by another name, its
forms are refused. Type the setup code there ("Code"), then:

1. "CUCM": the publisher, Cisco UMB's AXL account and its password, the AXL
   version and the CA certificate of CUCM's Tomcat (pasted as PEM, or "Use the
   Certificate Presented by CUCM" once its SHA-256 fingerprint is compared with
   CUCM's OS Administration page), tested live: a value that cannot work is not kept;
2. "Administrators": CUCM access control groups and accounts, read live, with the
   accounts that will be able to log in (refused if nobody);
3. "Finish" saves everything at once (nothing is saved before), uses up the code
   and restarts the service in normal mode: CUCM's admins then log in as usual.

The Unity Connection and Single Inbox steps come with phase 2.

A setup code works for an hour (`--minutes`), until the setup is done; only the
last one printed works. Wrong codes are limited per client address (they never end
the code). A new one: `sudo -u cisco-umb cisco-umb setup-code`. A code also opens
the wizard on a service that is set up, starting from the current settings: the
way back in when nobody can log in any more. The code is printed once, kept only
as a digest and never logged; the service's log records each opening of the wizard
with a code, and the address it came from.

### Upgrade an existing install

As root (upgrade cisco-apps first when this version of Cisco UMB needs a higher
level of it: the installer says so, and stops before any change, until it has it):

```bash
git -C /opt/cisco-umb/src pull --ff-only
bash /opt/cisco-umb/src/deploy/install.sh --dry-run
bash /opt/cisco-umb/src/deploy/install.sh
```

This version needs cisco-apps level 3 (the previous one, level 1): upgrade
cisco-apps first (`https://github.com/darkponay/cisco-apps`, its README.md,
"Upgrade").

An earlier install whose `/opt/cisco-umb/src` is a copy, not a clone (`git -C
/opt/cisco-umb/src status` says it is not a git repository): move it aside and
clone, then run the installer as above (the service keeps running from
`/opt/cisco-umb/venv` meanwhile):

```bash
mv /opt/cisco-umb/src /opt/cisco-umb/src.copy
git clone https://github.com/darkponay/cisco-umb.git /opt/cisco-umb/src
bash /opt/cisco-umb/src/deploy/install.sh
rm -rf /opt/cisco-umb/src.copy   # once the installer is done
```

What the installer does with what it finds:
- the host's name is the config page's (`web.admin_base_url`): another `--host`
  stops the installer before any change;
- `/etc/cisco-umb/config.toml` is left as it is (a setting of the config page
  still in it is ignored: `cisco-umb check` and `cisco-umb settings` name it);
- the systemd unit is replaced by Cisco UMB's; the one it replaces is kept as
  `/etc/systemd/system/cisco-umb.service.old`. Local changes go in a drop-in:
  `systemctl edit cisco-umb`;
- only Cisco UMB's two snippets and its product file are shown and replaced on yes
  (`.bak`). Say yes to the new ones of this version: the snippets now let Apache
  serve CUCM's images from cisco-apps' folder, and the product file no longer has
  keys (an older one's `logo` and `favicon` make `cisco-apps-update` warn);
- cisco-umb is restarted; Apache only if a snippet or the group changed;
- the root page is rebuilt by `cisco-apps-update`; the command's link is refreshed;
- no setup code once CUCM is set up.

A database migrated by a newer version refuses an older one ("created by a newer
version of Cisco UMB"): when a version changes the database's schema, this README
says so and asks for a backup of `/var/lib/cisco-umb` first.

### Uninstall

As root, Cisco UMB's own pieces only, in this order: the service; its snippets
and its product file, then Apache and the host's root page without them; then its
files and its user:

```bash
systemctl disable --now cisco-umb                # stopped, and no longer started at boot
site=$(cisco-apps-update --site)                 # the sites' folders: <site>.d/ and <site>-ssl.d/
rm -f /etc/apache2/$site.d/cisco-umb.conf /etc/apache2/$site.d/cisco-umb.conf.bak
rm -f /etc/apache2/$site-ssl.d/cisco-umb-ssl.conf /etc/apache2/$site-ssl.d/cisco-umb-ssl.conf.bak
rm -f /etc/cisco-apps.d/cisco-umb.toml /etc/cisco-apps.d/cisco-umb.toml.bak
gpasswd -d www-data cisco-umb                    # Apache no longer opens Cisco UMB's socket
apache2ctl configtest && systemctl restart apache2
cisco-apps-update                                # the host's root page no longer lists Cisco UMB
cp -a /var/lib/cisco-umb /root/cisco-umb.saved   # only if the database may be needed again
chown -R root:root /root/cisco-umb.saved          # (its user's number may be given to another user)
rm -f /etc/systemd/system/cisco-umb.service /etc/systemd/system/cisco-umb.service.old
rm -rf /etc/systemd/system/cisco-umb.service.d   # a drop-in (systemctl edit cisco-umb), if any
systemctl daemon-reload
rm -f /usr/local/bin/cisco-umb
rm -rf /opt/cisco-umb /etc/cisco-umb /var/lib/cisco-umb
userdel cisco-umb                                # and its group, cisco-umb (www-data left it above)
```

The database goes with `/var/lib/cisco-umb`: copy it first, as above, if it may
be needed again. It holds the passwords and keys set on the config page, so keep
the copy as private (`/root` is readable by root only). If `database.path` (in
`/etc/cisco-umb/config.toml`) names another folder, copy or delete that database
by hand.

Nothing shared is touched: cisco-apps' sites and their folders, the other
applications' snippets (Cisco PDM's, Cisco PRC's), `/var/www/cisco-apps` and the
Debian packages stay (they are cisco-apps'). Cisco
UMB never writes to CUCM: only its account and the `Cisco UMB API` access control
group stay there (see "CUCM setup"); delete them if nothing uses them any more.
Once the Unified Messaging services exist (phases 2 to 4), remove on each Stalwart
server the MTA hook that calls `http://<host>/umb/hook/<service>`, and delete the
accounts made for Cisco UMB in Unity Connection and Stalwart if nothing else uses
them: Stalwart would otherwise keep calling a hook that Cisco UMB no longer answers.

### Service, Apache and checks

```bash
journalctl -u cisco-umb -f        # "setup mode: CUCM is not set up yet" until the setup wizard is done
curl --unix-socket /run/cisco-umb/http.sock http://localhost/health
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' -H 'Host: svc.example.net' http://127.0.0.1/umb/
                                  # 301 to https://svc.example.net/umb/
```

Every refused login counts toward the account's lockout, so Cisco UMB is careful
with them. If CUCM refuses Cisco UMB's own password, Cisco UMB pauses its CUCM reads (`/health`
lists them as "paused", `"ready": false`, and the config page says when the next
try is), then sends one request again every 35 minutes, longer than CUCM's
30-minute lockout. So it recovers by itself once a lock ends (e.g. after the API
account's password was mistyped 5 times on ccmadmin). A changed password
does not: save the new one on "System > CUCM Settings" (it is tested before it is
saved), then "Restart Cisco UMB to Apply". Unity Connection, its mailbox store
and the Stalwart servers get the same kind of pause in later phases.

After fixing an account in CUCM, run `cisco-umb check` (the alias below).

Certificates: if the CUCM Tomcat certificate is not signed by a public CA, paste
its CA (or the self-signed certificate) as PEM on "System > CUCM Settings"
(or in the setup wizard).

The service listens on the Unix socket `/run/cisco-umb/http.sock`
(`web.listen_socket`). Only members of the `cisco-umb` group (`www-data` joins it)
can reach it. Port 80 passes only `/umb/hook/<service>` and `/umb/cuni` to it
(Stalwart and Unity Connection post there and follow no redirect); the rest of
`/umb/` is redirected to HTTPS. No other web application of this host should run
as `www-data`, since `www-data` can open the socket. Once the hook exists (phase
3), this must answer Cisco UMB's 403, not an Apache page:

```bash
curl -s -w ' %{http_code}\n' -H 'Host: svc.example.net' -X POST -H 'Content-Type: application/json' \
    --data '{}' http://127.0.0.1/umb/hook/example
```

Run the command line as the `cisco-umb` user, so that the database files keep the
right owner (as root, Cisco UMB refuses to open a database that belongs to
another user):

```bash
alias cisco-umb='sudo -u cisco-umb /opt/cisco-umb/venv/bin/cisco-umb -c /etc/cisco-umb/config.toml'
cisco-umb check
```

(`sudo -u cisco-umb cisco-umb check` works too: the installer links
`/usr/local/bin/cisco-umb`, and `/etc/cisco-umb/config.toml` is the default.)

### Config page (HTTPS)

The config page's address, `web.admin_base_url`
(`https://svc.example.net/umb/`), opens Cisco UMB's login page, or its About
page once logged in. The host's own root page (`https://svc.example.net/`) is
cisco-apps': its "Installed Applications" list shows Cisco UMB with the host's
other applications, and it is the one entry point to them.

Who is an admin is CUCM's decision. Cisco UMB reads from CUCM, every
`web.admin_refresh_seconds` (60, at most 300) and with its own AXL account, the
members of the access control groups in `web.admin_groups` ("Standard CCM Super
Users" by default), application users and active end users, plus the accounts
listed in `web.admin_users` (all three on "System > Configuration Site Access").
If the list cannot be read for 15 minutes, nobody is let in. Every admin manages
every Unified Messaging service and account, and every setting.

Admins log in with the account they use on Cisco Unified CM Administration, as on
Cisco PDM: an application user by one AXL request made with that account, an end
user by User Data Services (`web.login_domain` lets them type just the part before
`@`). Cisco UMB never checks a password itself and never stores or logs one. A
wrong password, an account that is not an admin and a missing role get the same
answer, never sooner than 1.5 seconds. Failed logins are counted per account and
per client address: after 3 failures for an account (10 for one address; 2 for
Cisco UMB's own CUCM account), Cisco UMB stops trying it until 30 minutes have
passed without a failure. These are Cisco PDM's numbers, and each application
counts its own: an admin who mistypes in both can reach CUCM's limit of 5, a risk
accepted on purpose. Sessions end after 30 minutes idle, 8 hours at most, or when
the service restarts.

The pages look and work like CUCM's own administration pages, as Cisco PDM's do,
in English only. Their Cisco images (logo, header and toolbar images, icons,
favicon) are cisco-apps' copies of the CUCM publisher's own: Apache serves them
from `/var/www/cisco-apps/cucm/` at `/umb/static/cucm/`, and Cisco UMB never
fetches or serves them; any of them may be missing, the pages then keep their
colours. Cisco UMB shares the origin `https://svc.example.net` with
Cisco PDM and Cisco PRC, with its own cookies (`__Host-cisco-umb`), HTTPS marker
and path.

## CUCM setup

### API user (AXL)

1. **User Management > User Settings > Access Control Group > Add New**: name
   `Cisco UMB API`, then **Assign Role to Group**: `Standard AXL API Users`,
   `Standard AXL Read Only API Access`.
2. **User Management > Application User > Add New**: user ID `cisco-umb-api`, a
   strong password, member of `Cisco UMB API`. (The setup wizard takes any
   application user with these roles, `axluser` too, as Cisco PDM does.)
3. **Cisco Unified Serviceability > Tools > Service Activation**: **Cisco AXL Web
   Service** active on the publisher.

If `cisco-umb check` reports that the SQL query is refused, replace `Standard AXL
Read Only API Access` with `Standard AXL API Access`. Cisco UMB never writes to CUCM.

## Unity Connection setup

Phase 2: the service account (`svc-bridge`, say) with the roles `Mailbox
Access Delegate Account` and `Help Desk Administrator`; the mailbox store; CUNI by
host name; the credential lockout policy.

### Email languages

Phase 3: the emails follow each user's language in Unity Connection.

## Stalwart servers

Phases 3 and 4, one Unified Messaging service per server: the `voicemail@<domain>`
account and its permissions, an API key with exactly the permissions Cisco UMB
uses, the MTA hook, full-text search on.

## Configuration and secrets

Cisco UMB is configured on its config page, with no secret file to fill. Two places:

- **The bootstrap file**, `/etc/cisco-umb/config.toml` (see `config.example.toml`):
  what Cisco UMB needs before its database and pages exist. The installer writes
  it; edit it by hand only to change the config page's address or where Cisco UMB
  listens (then `systemctl restart cisco-umb`): `database.path`, where the service
  listens (`web.listen_socket`, or `web.listen_host`, `web.listen_port` and
  `web.trusted_proxies`), and `web.admin_base_url`, the config page's own address
  (every form's origin is checked against it, the setup wizard's first).
- **The config page**, for everything else, kept in the database:

  | Page | Settings |
  |---|---|
  | "System > CUCM Settings" | `cucm.publisher`, `cucm.api_user` and its password, `cucm.axl_version`, the CA certificate (pasted as PEM: `cucm.ca_pem`) |
  | "System > Configuration Site Access" | `web.admin_groups`, `web.admin_users`, `web.login_domain`, `web.timezone`, `web.admin_refresh_seconds` |

  Unity Connection Settings, Single Inbox Settings and the Unified Messaging
  services and accounts come in later phases. Each page shows where each value
  comes from ("database" or "default"), checks the values, and tests live what
  needs it before saving. Saved settings apply when Cisco UMB restarts ("Restart
  Cisco UMB to Apply": systemd starts it again, exit status 75); that logs everyone out.

`cisco-umb settings` lists every setting with its value and where it comes from,
and whether the service would start in setup mode; for a password, only where it
comes from.

Passwords and keys are kept in the database as they are, not encrypted: Cisco UMB
makes the database and its `-wal` and `-shm` files readable by the `cisco-umb`
user only (mode 600). Its backups must stay as private: whoever can read one can
read the passwords. They are never shown again on a page, logged or printed by a
command.

Unknown or misspelled settings in the file are refused, so a typo never falls
back to a default silently.

## Commands

```bash
cisco-umb setup-code                    # a one-time code for the config page's setup wizard (printed once,
                                        # valid 60 min: --minutes; the previous code stops working);
                                        # --if-needed: only while CUCM is not set up (the installer)
cisco-umb settings                      # every setting the config page sets: its value, where it comes
                                        # from (database, default); a password: where only
cisco-umb check                         # CUCM (AXL, UDS, the admin list) and the database
                                        # (in setup mode: says so first, and does not test CUCM)
cisco-umb admins                        # who CUCM makes an admin of the config page, and how
                                        # each password will be checked (AXL or UDS)
cisco-umb admins test axluser           # check one admin's password with CUCM, once, as the
                                        # login page will (a wrong one counts toward the lockout)
cisco-umb serve                         # the service (systemd runs it)
```

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[test]'
.venv/bin/pytest
```

Parts of the code are copied from Cisco PDM
(`https://github.com/darkponay/cisco-pdm`). On a host where Cisco UMB is
installed, run the suite from a copy in a temporary folder as `nobody`, one run at
a time, never in `/opt`. The Docker
bridge's own tests are in `tests/bridge/` until the native version replaces it;
its live tests (`tests/bridge/test_live_stalwart.py`) run only against a
throwaway Stalwart: they delete mail, so never point them at a real server.
