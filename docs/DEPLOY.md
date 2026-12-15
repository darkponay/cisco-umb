# Deployment

For the mail server (`mail`, 192.0.2.14 below: use yours), folder `/opt/compose/cuc-bridge`.
`voicemail@example.com` in the commands stands for your voicemail address. Nothing here
touches the Stalwart Compose stack, certificates or Domain settings, and the
bridge joins none of Stalwart's Docker networks.

Docker commands need `sudo` on this host, and `python3 tools/stalwart_setup.py` must
run without it, because it uses the admin key from your own environment.

Do one step at a time. Step 7 and step 8 are the ones that matter most: they test
what could not be tested without a real Unity Connection.

Passwords are typed at hidden prompts and stored in `./secrets`, never in `.env`
or in chat. The one secret in `.env` is the CUNI path in step 10, which is why it
is mode 600.

## 1. Unity Connection service account

In Cisco Unity Connection Administration:

1. Users > Users > Add New. Alias `svc-bridge`, a user without voice mail.
2. Edit > Change Password, Web Application. Set a long password. Under Password
   Settings, clear "User Must Change at Next Sign-In" and check "Does Not Expire".
3. Edit > Roles. Assign `Mailbox Access Delegate Account` and `Help Desk Administrator`,
   and remove any other role. The template for users without voice mail gives
   `System Administrator` by default.

Cisco does not say which roles these calls need. These two passed steps 7 and 8 on
version 15, and without `Help Desk Administrator`, listing users fails with 403. CUNI
in step 10 needs administrative credentials, so it may want `System Administrator`.

Nothing else changes on Unity Connection or CUCM.

## 2. AD account for the voicemail address

Create an AD user with mail `voicemail@example.com`, as for any other mailbox,
and sign in with it once so Stalwart creates the account.
It is the sender of the voicemail emails and the address of email to voicemail.

## 3. Copy the project

On `mail`, create the folder and make it yours, so that `data` and `secrets`
end up owned by you and the container can read them:

```bash
sudo mkdir -p /opt/compose/cuc-bridge && sudo chown "$(id -u):$(id -g)" /opt/compose/cuc-bridge
```

Copy this project into it, then:

```bash
cd /opt/compose/cuc-bridge && mkdir -p data secrets && chmod 700 secrets && cp .env.example .env && chmod 600 .env
```

Edit `.env`: set `BRIDGE_UID` and `BRIDGE_GID` to the output of `id -u` and `id -g`,
and `CUC_URL`, `CUC_USER`, `STALWART_URL` and `VOICEMAIL_ADDRESS` to your own values
(its values are examples). Leave `SYNC_USERS` empty for now. In `compose.yml`, set the
`dns:` line to your LAN's DNS servers and uncomment it, or leave it out (its addresses
are examples too).

If Unity Connection's certificate is not from a public CA, copy the CA to
`secrets/ca.pem` and add `CUC_CA_FILE=/secrets/ca.pem` to `.env`.

## 4. Store the Unity Connection password

```bash
( umask 077; read -rsp 'Password of svc-bridge: ' p; printf '%s\n' "$p" > secrets/cuc_password; unset p; echo )
```

## 5. Create the Stalwart API key

This uses the admin key `stalwart-cli` already has. It adds `impersonate`,
`sysAccountGet`, `sysAccountQuery`, `unlimitedUploads` and `unlimitedRequests` to the
voicemail account, then writes a key limited to what the bridge needs.

```bash
python3 tools/stalwart_setup.py key --address voicemail@example.com --out secrets/stalwart_api_key
```

## 6. Build

```bash
sudo docker compose build
```

## 7. Preflight check

Read-only. Replace `alias` with your own Unity Connection alias.

```bash
sudo docker compose run --rm bridge python -m ciscoumb.bridge.check alias
```

Every line should say `OK`, and the attachment line shows the recording format.
Leave yourself a voicemail first, so the message checks run.

## 8. Test that reading clears the lamp

Cisco documents the call but shows no sample of it. This flips Read on your newest
message and restores it after 20 seconds, so watch the phone lamp. Have exactly one
unread voicemail waiting, because the lamp stays on while any other is unread.

```bash
sudo docker compose run --rm bridge python -m ciscoumb.bridge.check alias --toggle-read
```

The output should end with `OK   Read can be changed through CUMI`, and the lamp
should go off, then come back. If not, stop here: the read sync depends on it.

## 9. Start with one user

Set `SYNC_USERS=alias` in `.env`, then:

```bash
sudo docker compose up -d
```

```bash
curl -s http://192.0.2.14:8787/health
```

Expect `"status": "ok"` and `"mailboxes": 1`. Existing voicemails are imported on
the first pass, and until it ends the status is `degraded` with `lastPass` at 0, so
repeat the command until it says `ok`. An empty reply means it is not listening yet.

The reason for any failure is in the logs (command below), not in this reply. Then
check each of these:

| Do this | Expect |
|---|---|
| Leave a voicemail | Email in the inbox within a minute, WAV plays, lamp on |
| Read the email in Bulwark | Lamp off within 10 seconds |
| Mark it unread | Lamp back on |
| Listen on the phone | Email turns read within a minute |
| Delete the email | Message gone from the phone menu |
| Delete a message on the phone | Email in Deleted Items within about 2 minutes |
| Move a deleted email from Trash back to the inbox | Voicemail back on the phone within 20 seconds, lamp on if the email is unread |
| Delete an unread email in Outlook, then move it back to the inbox | Same as above, because Outlook replaces the email each time. Allow 30 seconds for each move |
| Check **Mark Secure** under the user's Edit > Message Settings, leave a message from an outside phone, then uncheck it | Email with no attachment. If audio is attached, do not add users |

If something looks wrong:

```bash
sudo docker compose logs --tail 50 bridge
```

## 10. Optional: instant notifications with CUNI

Without this, a new voicemail waits for the next listing. With it, Unity Connection
tells the bridge at once. Polling stays on either way, because CUNI events are lost
if Unity Connection reboots.

```bash
( umask 077; openssl rand -hex 24 > secrets/cuni_secret ) && sed -i "s#^CUNI_CALLBACK_URL=.*#CUNI_CALLBACK_URL=http://192.0.2.14:8787/cuni/$(cat secrets/cuni_secret)#" .env
```

This writes the secret and sets `CUNI_CALLBACK_URL` in `.env`, without printing it. Then:

```bash
sudo docker compose up -d
```

Unity Connection must reach 192.0.2.14 on port 8787. That port is open to the whole
LAN: the hook needs its token and this callback its secret, but you can also firewall
it to Unity Connection and the Stalwart host. After a minute, the logs
should show `CUNI subscription renewed`. If they show `subscribe failed`, the bridge
carries on polling.

Cisco's FAQ both allows and denies HTTPS callbacks, so this uses HTTP on the LAN.
The secret in the path is what protects it.

## 11. Optional: email to voicemail

Wait until the certificate test is finished, because this reloads Stalwart's settings.

```bash
python3 tools/stalwart_setup.py hook --address voicemail@example.com --url http://192.0.2.14:8787/hook --token-file secrets/hook_token
```

Restart, because the bridge reads the token only when it starts:

```bash
sudo docker compose restart bridge
```

The hook only runs for authenticated mail addressed to the voicemail address, so
ordinary mail never reaches the bridge. If the bridge is down, that mail gets a
temporary failure and everything else is unaffected.

Test it: from Bulwark, send a WAV to `voicemail+<extension>@example.com`. Then send
one without a WAV: you should get an error saying to attach one.

## 12. Add the other users

Add aliases to `SYNC_USERS`, comma separated, or empty it to include everyone with
a matching Stalwart account. Then `sudo docker compose up -d`.

## Rollback

Mind the folder: the same command in `/opt/compose` would stop all your mail.

```bash
cd /opt/compose/cuc-bridge && sudo docker compose down --rmi local
```

Emails already imported stay in the mailboxes, and voicemails stay on Unity
Connection. To remove the rest:

1. Disable `svc-bridge` on Unity Connection.
2. In the Stalwart web admin, delete the API key and any MTA hook, then reload
   the settings, or mail to the voicemail address keeps failing.
3. Also there, remove `impersonate`, `sysAccountGet`, `sysAccountQuery`,
   `unlimitedUploads` and `unlimitedRequests` from `voicemail@example.com`.
4. Delete the AD user from step 2 if nothing else uses it.
5. Delete this folder.

A CUNI subscription lapses by itself within 7 days.
