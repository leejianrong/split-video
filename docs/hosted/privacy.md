# Privacy notice

> **DRAFT for legal review.** This describes what the software does. It is not legal advice and has not been reviewed by a lawyer. The operator (the person or company running a deployment) must read it, correct it for their situation and jurisdiction, and fill in their contact details before inviting anyone. Items in square brackets are for the operator to fill in.

This notice is for people who use a hosted split-video service run by **[operator name and contact address]**. It says what the service stores, where, who can see it, how long it keeps it, and how you take your data out or have it deleted. The numbers match the [capacity model](capacity-model.md) and [lifecycle](lifecycle.md).

## What is stored

| What | Where | Who can see it |
| --- | --- | --- |
| Your account: the identifier and email address the sign-in provider gives us, your display name, when you signed up, whether you are suspended or closed | the operator's database | you; the operator (admin) |
| Your sign-in sessions (a hash of the session token, expiry) and API keys (a hash and a visible prefix; the secret is shown once and not kept) | the database | you (your own keys); the operator sees that they exist |
| Your recordings, the renders you make from them, and derived files (previews, thumbnails, caches) | the operator's object store, under a prefix that belongs to your account | you, and anyone you give an API key to; the operator (admin) can reach the store |
| Your projects: edit decisions, timelines, undo history | the database | you |
| Your jobs (analysis, previews, renders) and their results | the database | you |
| Usage: request counts per key, storage used | the database | you; the operator |
| Reports you file about content, and a hash of any file removed for abuse | the database | you (your own reports); the operator |
| An audit log of operator actions on accounts (who did what, when) | the database | the operator |
| Server logs of requests (path, status, timing) | the operator's cluster | the operator |

The service does not look at what is in your videos: no content analysis for advertising, no training of models on your recordings. It does check each upload for being a supported media file and, if the operator has configured one, runs a malware scanner on it (the scanner sees the file and reports clean or not). Files that fail are quarantined and an operator can see them to deal with them (see [safety](safety.md)).

## Where it is processed

On the operator's own cluster. There are **no other subprocessors** beyond the operator's cluster and **Cloudflare**, which carries the traffic to the service (it sees connection metadata and encrypted traffic in transit). The sign-in provider is the operator's chosen OpenID Connect provider **[name]**: it knows you signed in and gives us your identifier, email and name. **[Operator: list anything you add.]**

## How long it is kept

- Your recordings and projects: while your account is active.
- Renders and derived files: **30 days** after they were made or last written, then removed (a render can be made again from your project).
- Something you delete (a project or a recording): **7 days in the trash**, where you can restore it, then removed for good. While in the trash it still counts against your storage.
- A closed account: the data is deleted **30 days after you close it**. Until then an operator can reopen it if you ask.
- Backups of the database, if the operator keeps them, age out in **[14] days** (the [threat model](threat-model.md) plans 14). **Original recordings are not backed up in the beta**, so keep your own copy.
- The audit log and the hashes of removed files are kept as long as the operator needs them to run the service safely. **[Operator: state the period.]**

## Your choices

- **Export** everything: in the app, Settings, "Export my data", or `GET /api/v1/account/export`. You get your projects (as files that any split-video opens) and a time-limited link for every recording and render.
- **Delete** your account: in the app, Settings, "Delete my account" (type your account id to confirm), or `POST /api/v1/account/close`. Sessions and keys stop working at once and the data is deleted after 30 days. Ask the operator to delete sooner, or to reopen the account within the 30 days.
- **Delete one thing**: delete the project or recording in the app (7 days in the trash; "Empty now" there removes it at once).
- **Questions or requests** about your data: **[operator contact]**. **[Operator: add the rights your jurisdiction gives people and how you answer them.]**

## What the operator does not promise

No guarantee that data is never lost (single machine, see above), or of availability. See the [terms](terms.md).
