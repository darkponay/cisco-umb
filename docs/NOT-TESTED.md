# What was and was not tested

Steps 1 to 9 of [DEPLOY.md](DEPLOY.md) ran on real servers: Unity Connection
version 15 and Stalwart, for one user. The exception
is restoring an email from Trash and following what Outlook does to an email it moves,
which the bridge has not yet done on them. CUCM was not touched, but the lamp it drives
was watched.

Everything else on the Cisco side was tested only against `tests/bridge/fake_cuc.py`, which
I wrote from Cisco's documents and samples. A pass there proves the bridge matches
my reading of those documents. It does not prove a real server behaves that way.

## Proved on your servers

- **Reading clears the lamp.** `PUT /vmrest/messages/<id>` with `<Read>` changed a
  message's read state, and the phone lamp went off, then came back when it was
  restored.
- **Roles.** `Mailbox Access Delegate Account` and `Help Desk Administrator` were
  enough for all of this. Without the second, `/vmrest/users` gives 403.
- **Acting on another user** with `userobjectid`: listing, reading, fetching audio
  and changing Read.
- **Message format.** The JSON listing, detail, `Attachments` shape and caller
  fields. Recordings are A-law, 8 kHz, 8 bit, and they play after conversion.
- **The sync, both ways.** 21 voicemails imported with no duplicates. New messages,
  read, unread and deletes all followed, on the phone and in Bulwark.
- **Secure messages.** A message marked secure through **Mark Secure** arrived as an
  email with no audio. `Sensitivity` was not tested apart from `Secure`.
- **The undelete call.** `POST /vmrest/messages/<id>?method=undelete` is not in
  Cisco's guide. Run by hand, it answered 202 and brought one unread message back
  from Deleted Items to the inbox, with the same `MsgId`, and the lamp came back on.
- **Classic Outlook replaces an email it moves.** Over IMAP, deleting or moving left
  a new email with a new id, the same headers and read state, and no `$voicemail`.
  Outlook's Deleted Items is Stalwart's Trash folder. Deletes in step 9 passed only
  because the bridge took each one for a permanent delete, which also stopped it
  following that message.
- **Finding those copies.** The search by sender found all 15 tagged emails and all
  11 copies. Filters on a header, even `Message-ID`, find nothing on Stalwart.
- **Stalwart.** `stalwart_setup.py` with your admin key, and an API key with
  `impersonate` reading an AD user's mailboxes through an AD account.
- **The route and TLS.** From the container to both servers by name, with
  certificates verified.
- **Docker.** The image builds and runs one-off commands under the settings in
  `compose.yml`.

## Tested for real, on this PC

Against Stalwart v1.0.1 Community, the Windows release, running on this PC with
its internal directory:

- Every sync scenario, through JMAP, with the actual API key permissions from
  `tools/stalwart_setup.py`.
- The real bridge process end to end, with only Unity Connection faked.
- Moves as Outlook makes them, imitated by uploading the same message again and
  destroying the first one. No real IMAP client took part.
- The MTA hook, through JMAP submission (Bulwark's path) and authenticated SMTP
  (Outlook's path, though without TLS).
- That a normal user cannot reach another mailbox, and that ordinary mail does not
  reach the hook.
- The hourly upload limit: a key without `unlimitedUploads` got HTTP 429 after 40 MB,
  and the key the tool issues uploaded all 80 MB.

The code also went through independent reviews, each finding checked by a second
reviewer trying to refute it. Those reviews read Cisco's documents and Stalwart's
source. They cannot replace a run against a real server either.

## Unity Connection: ordered by risk

| # | Assumption | Basis | If wrong | How to find out |
|---|---|---|---|---|
| 1 | `EmailAddress` is on the user object | Inferred from the documented query filter. `check` printed the right address, but the fallback gives the same one here | Falls back to `alias@domain`, or use `USER_MAP` | A user whose address differs from their alias |
| 2 | An administrator can send as another user | Cisco's sample sends with that user's own password | Email to voicemail gets a 451 | Step 11 |
| 3 | `(DtmfAccessId is 1002)` works on `/vmrest/users` | Seen only on a different endpoint | "No user has extension" | Step 11 |
| 4 | CUNI works on version 15 as in the sample | Cisco tested up to 14. Upgrades drop subscriptions, and the bridge renews daily | No instant events; polling still works | Step 10 |
| 5 | CUNI's `mailboxId` is the user's alias | One Cisco sample, `abell` | Events ignored until the next poll | Step 10 |
| 6 | Transcripts appear as a text attachment | One Cisco community post | No transcript in the email | Needs SpeechView |
| 7 | Paging: `@total` is honest and `pagenumber` is honoured | Cisco's samples only. 21 messages fit on one page, so it has not been exercised | Above 100 voice messages a user's listing could fail, or stay partial | `check` shows the count; compare it with the phone |
| 8 | `From.DtmfAccessId` holds the sender's extension | Cisco's pages spell it two ways, and the code reads both | Falls back to the caller number, so a voice reply could go to the phone they called from | Reply to a colleague's voicemail in step 11 |
| 9 | Undelete keeps a read message read | Seen for one unread message only; Cisco's notification guide implies it | A restored read email turns unread and the lamp comes on | Restore a read email from Trash in step 9 |
| 10 | Undelete answers 400, 404 or 410 when it cannot restore a message | Refusals never seen. The bridge lists Deleted Items first, so this takes a race. Those three are tried again at the next listing | Any other answer also fails each pass, and `/health` says `degraded` until the email goes back to Trash | Logs |

## Outlook and Stalwart's search

| # | Assumption | Basis | If wrong | How to find out |
|---|---|---|---|---|
| 11 | Outlook's copy can be found within two looks, about 10 seconds, of the old email going | The search lagged at most 0.13 s on this PC. The time between Outlook's two steps was never measured | A move counts as a permanent delete, and a restore is lost: the email stays and the voicemail stays deleted. A lost restore needs a hand fix | `email of message ... is gone, look 2` in the logs during a move. `MISSING_PASSES=6` gives it a minute, and also slows a delete on the phone |
| 12 | Outlook removes the old email at once | Seen on this profile: 26 emails for 26 messages, nothing left behind. Microsoft also describes a mode that only marks messages as deleted | The lamp follows only when Outlook purges, because the old email is still there | Another Outlook profile |

## Stalwart on your server

- **The source address.** The source Stalwart sees for the bridge may be a Docker
  gateway in 10.x, which your `AllowedIp` entries do not cover. Real requests do not
  count as port scans, but if the logs show connection errors, look here first.
- **Display.** How Bulwark and Outlook show these emails has not been checked. I
  found no inline audio player in Bulwark, so expect to download the WAV to play it.

## Not run yet

- **The long-running service.** `mem_limit` and the health check have not been
  exercised on the server, and peak memory was measured on Windows.
- **Unity Connection clusters and failover.** The bridge talks to one address.
- **Scale.** Tested with a handful of messages per test. The bridge does one full
  comparison per user per minute, fine for tens of users, not thousands.
- **Long-running behaviour,** such as change-log expiry on a real server. That path
  was tested only with the fake mailbox.
