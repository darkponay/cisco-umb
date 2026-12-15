# Research summary and feature mapping

## Short answer

Unity Connection cannot be pointed at Stalwart. Its Unified Messaging service only
speaks EWS (Exchange 2016/2019), Microsoft Graph (Office 365, from 15SU4) and the
Gmail API. Stalwart v1.0.1 has none of those: there is no EWS, Graph or MAPI code
in its source tree. So a bridge is needed.

The bridge uses Cisco's APIs on one side and JMAP on the other. They are all
documented, except the undelete call behind restoring from Trash, which was found by
testing on version 15. That covers voicemail in the mailbox, read and delete sync, and the lamp. It cannot give
Unity Connection access to email, calendars or contacts, because Unity Connection
only reads those from Exchange, Office 365 or Google.

## How Cisco does it

**CUCM to Unity Connection.** A SIP trunk per server, or SCCP ports. In order: SIP
trunk security profile (Accept Out-of-Dialog REFER, Accept Unsolicited Notification,
Accept Replaces Header), SIP profile, trunk (Redirecting Diversion Header Delivery),
route pattern, route group, route list, voice mail pilot, voice mail profile, then the
phone system, port group and ports on Unity Connection. Over SIP the lamp is an
unsolicited NOTIFY, so no MWI on/off numbers are needed.

**Unity Connection to Exchange.** One AD service account with the ApplicationImpersonation
role, so no user passwords are stored. Basic or NTLM over HTTPS, to `/EWS/Exchange.asmx`,
found through Autodiscover or a named server. Exchange pushes notifications to port
7080, with a keep-alive every 5 minutes per mailbox. Stale mailboxes are resubscribed
after about 15 minutes. Office 365 from 15SU4 uses Graph with OAuth2 only.

**Single Inbox.** The voicemail lands on Unity Connection first and is copied to the
mailbox. Status and deletes sync both ways. A "Voice Outbox" folder carries messages
recorded in ViewMail. Secure messages stay on Unity Connection and the mailbox gets a
decoy. The lamp is always driven by Unity Connection; Exchange only feeds it read state.

**Features that need Exchange, Office 365 or Google.** TTS of email, meetings by phone
(list, accept, decline, cancel) and contact import for Personal Call Transfer Rules
and voice dialling.

**ViewMail for Outlook.** Needs an Exchange account in Outlook, or an IMAP account
pointing at Unity Connection itself.

**Other interfaces.** CUMI for messages, CUPI for users, CUNI for event notifications
(not queued, lost on reboot), Message Actions with an SMTP smart host, and Unity
Connection's own IMAP and SMTP.

## What Stalwart v1.0.1 Community really offers

Read from the source and then tried on a real instance.

| Capability | Finding |
|---|---|
| Impersonation | Yes, the direct match for ApplicationImpersonation. The `impersonate` permission works with a narrowed API key, on every JMAP method used here |
| JMAP mail, blobs, change tracking | Yes |
| JMAP calendars, contacts, Sieve, vacation | Yes, but Unity Connection has no way to read them |
| MTA hooks, milter, webhooks | Yes, in Community. Webhooks carry server events, not per-user flag changes |
| Push across accounts | Not usable from one service key, so the bridge polls `Email/changes` |
| `Principal/query` | Refused by default, so accounts are found with `x:Account/query` |
| Header search | Only some headers. Custom ones and Message-ID return nothing, so emails are found by the `$voicemail` keyword |
| Upload limit | 50 MB an hour per account, unless the key holds `unlimitedUploads`. Measured: HTTP 429 after 40 MB without it |
| EWS, Graph, MAPI, telephony, TTS | No |

Four behaviours of the real server shaped the code, and none were visible from the
documentation alone:

- The session returns absolute URLs with the public hostname, so the bridge keeps
  only the paths and uses its own configured address.
- An email created and then changed between two polls is reported as `created` only.
- An email created and destroyed between two polls is not reported at all, so the
  change log only triggers a comparison and never decides anything.
- The MTA hook's `discard` makes a JMAP submission look failed, and the envelope loses
  `+1002`. The bridge uses `deleteRecipient` and reads the extension from the headers.

## Feature mapping

| Cisco + Exchange feature | On Stalwart | Verdict |
|---|---|---|
| Service account with impersonation | API key with `impersonate` | Direct equivalent, tested |
| Voicemail copied into the inbox with WAV | CUMI read, JMAP `Email/import` | Built |
| Heard on phone marks read in mail | CUNI event or CUMI listing, then `Email/set` | Built |
| Read in mail marks heard | Mailbox comparison, then CUMI `PUT` | Built, needs step 8 of the deployment |
| Delete sync both ways | Trash and CUMI soft `DELETE` | Built |
| MWI follows the mail client | Indirect: Unity Connection sends its own NOTIFY | Built, needs step 8 |
| Periodic full resync | Every listing compares everything | Built |
| Secure messages | Decoy email | Built, phone playback only, no ViewMail streaming |
| Transcripts | Text added to the email when already available | Built, unconfirmed |
| Sending voice from the mail client | Email with a WAV, through an MTA hook | Built, not like ViewMail recording |
| ViewMail for Outlook | Needs an Exchange account | **Not possible.** WAV attachment instead |
| TTS of email by phone | Unity Connection cannot read Stalwart | **Not possible without faking Exchange** |
| Meetings by phone | Same | **Not possible without faking Exchange** |
| Contacts and calendar-based transfer rules | Same | **Not possible without faking Exchange** |
| Voice Outbox folder | Not needed by this design | No equivalent |

## Designs considered

**Bridge on Cisco's APIs (built).** Nothing Exchange-like is faked and CUCM is not touched.

**Relay only, no code.** "Accept and Relay the Message" with Stalwart as smart host. A
one-way copy: reading it in mail does not clear the lamp. Still a useful fallback.

**Exchange or Graph emulator (not built).** A fake server so Unity Connection believes it
talks to Exchange, and the only route to TTS, meetings and contacts. Cisco does not
document which calls it makes, so it would have to be built from `CsEws` traces on the
real server, and any service update could break it. The AD authentication endpoint and
resource URI are configurable fields on 15SU4 and later, so a Graph emulator is
conceivable, but it has the same problem.

## Sources

- [Unified Messaging Guide 15, Configuring](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/15/unified_messaging/guide/b_15cucumgx/b_15cucumgx_chapter_01.html)
- [Unified Messaging Guide 15, Introduction](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/15/unified_messaging/guide/b_15cucumgx/b_15cucumgx_chapter_00.html)
- [Design Guide 15, Single Inbox](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/15/design/guide/b_15cucdg/b_15cucdg_chapter_010100.html)
- [Design Guide 15, Overview](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/15/design/b_15cucdg/b_14cucdg_chapter_00.html)
- [System Administration Guide 15, Messaging](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/15/design/b_15cucsag/b_12xcucsag_chapter_01010.html)
- [Release Notes 15SU4](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/15/readme/b_15su4cucrn.html)
- [CUCM SIP integration guide, Connection 14](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/14/integration/cucm_sip/b_14cucintcucmsip/b_14cucintcucmsip_chapter_010.html)
- [CUCM 15 System Configuration Guide](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/cucm/admin/15/systemConfig/cucm_b_system-configuration-guide-15/cucm_b_system-configuration-guide-14_chapter_011000.html)
- [Technote 118883, sync between Connection and Exchange](https://www.cisco.com/c/en/us/support/docs/unified-communications/unity-connection/118883-technote-cuc-00.html)
- [Technote 116001, Single Inbox troubleshooting](https://www.cisco.com/c/en/us/support/docs/unified-communications/unity-connection/116001-uc-singleinbox-00.html)
- [CUMI API](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/REST-API/CUMI_API/b_CUMI-API/b_CUMI-API_chapter_01.html)
- [CUNI API, subscribing](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/REST-API/CUNI_API/b_CUC_CUNI_API/b_CUC_CUNI_API_chapter_010.html)
- [CUNI API, event schema](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/REST-API/CUNI_API/b_CUC_CUNI_API/b_CUC_CUNI_API_chapter_01.html)
- [CUPI User API](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/REST-API/CUPI_API/b_CUPI-API/b_CUPI-API_chapter_011101.pdf)
- [ViewMail 14 release notes](https://www.cisco.com/c/en/us/td/docs/voice_ip_comm/connection/14/vmo/b_14cucvmorn.html)
- [Cisco's Python samples for these APIs](https://github.com/CiscoDevNet/unity-connection-apis-python-samples), the source of the CUNI subscribe and CUMI send formats
- Stalwart source, tag v1.0.1: `crates/common/src/auth/`, `crates/jmap/src/api/`, `crates/smtp/src/inbound/hooks/`, `resources/schema/schema_oss.json.gz`
