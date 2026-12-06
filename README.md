# Hermes Proactive Secretary

A plugin for an existing Hermes profile. It reads the sources you authorise, sends a short notice when something needs you, and delivers reminders you asked for. An opt-in adds a scheduled copy of your ordinary agent that investigates, keeps follow-ups and stages drafts. Same profile, tools, memory and permissions.

Version 1.2.1, for Linux or macOS with `hermes cron`.

```bash
hermes plugins install Akuyumu/hermes-proactive-secretary --no-enable
hermes plugins enable hermes-proactive-secretary
hermes secretary doctor
```

## What this feels like

Ordinary notices arrive one at a time. Each passes quiet hours, a minimum gap between messages, duplicate suppression, your optional daily ceiling and its own expiry.

Answer a notice the way you would answer a person: `done` when handled, `stop` to stop that item, `later 30` to snooze it. Send the answer as your whole reply; the agent supplies the words that identify which notice you mean. A reply the tool cannot read that way is refused.

## What you get

**A notice lane.** Monitoring collects from enabled sources, keeps what changed, and gates each candidate. `hermes secretary status` reports checks, skips and coverage gaps.

**Requested reminders.** "Remind me on Thursday about the parcel" can be stored as a requested reminder. Dispatch uses your configured Hermes route without a model call and can run during ordinary quiet hours or after the ordinary cap.

**An optional background agent.** With `--with-portal`, a scheduled Hermes session keeps follow-ups with an expiry, investigates, proposes one bounded notice through the gates, and stages drafts. `--with-preparation` adds a script job for briefings and draft skeletons; it is off until you enable it and choose scopes.

**Your corrections.** Closing a topic stores a closure until a date or until you reopen it. Context notes are advisory, expire, and never grant access.

## How it works

Four jobs exist; `setup` arms the first two, and the other two are opt-ins.

1. **Monitoring**, every 15 minutes: collection, the gates, delivery. Judgment may use your configured model route.
2. **Reminders**, every minute: a `--no-agent` script job; no model.
3. **The portal** (`--with-portal`): an ordinary Hermes session, created at the 3-hour default cadence. `hermes secretary cadence apply` converts it to a 15-minute tick; the gate then wakes the agent only after your interval, so the tick is a check, not work every 15 minutes.
4. **Preparation** (`--with-preparation`): a script job every 10 minutes, silent unless an artifact is queued.

## Requirements

- A Linux or macOS host with plugin support and a working `hermes cron`.
- Private sources need their accounts connected and scoped separately. The plugin never connects one.
- Model-dependent lanes — monitoring judgment and private preparation — need the host's strict auxiliary task contract, not just a working chat model. `hermes secretary status` reports it as `configured_model_calls_allowed`; when false those lanes stay off instead of borrowing your chat model. Reminders need no model.

## Install

The two plugin commands install it; `doctor` checks the result. Pin a reviewed release with `--ref <commit>`. Host compatibility and upgrades: [installation guide](docs/INSTALLATION.md).

## First run

Choosing what it may read happens in chat. On a fresh profile with plugin state available, the first eligible one-to-one message can invite you to the interview. Use `/secretary setup` to start or resume it. It asks for timezone, one delivery route, daily ceiling, quiet hours, autonomy and sources. Job setup is separate.

Then arm the jobs:

```bash
hermes secretary setup --no-cron --deliver local  # offline checks, no jobs
hermes secretary setup --deliver local  # arm the two default jobs, output local
hermes secretary setup --deliver telegram:YOUR_CHAT_ID  # arm with a destination you can see
```

Add `--with-portal` and `--with-preparation` when you want them. Start with `local` to see what it would have sent. `setup` reports the destination as unverified; confirm it with one test notice.

## Everyday controls

In chat, the main `/secretary` commands are `setup`, `status`, `pause`, `resume` and `disable`. `pause` stops collection and delivery, reminders included; `resume` reports whether owned jobs are recorded; `disable` pauses and removes only plugin-owned jobs.

From the terminal:

| Command | What it does |
|---|---|
| `hermes secretary status` | Enabled state, jobs, last run, coverage, counts |
| `hermes secretary doctor` | Check the install and configuration |
| `hermes secretary deliveries --since 2026-11-24` | Notices handed to Hermes recently |
| `hermes secretary reminders list` | Reminders you asked for |

A global pause is absolute: reminders stay registered but are not read or sent until you resume, then may fire late. Resume does not recreate removed jobs.

## The tools your agent gets

| Tool | Purpose |
|---|---|
| `secretary_onboarding` | Inspect, preview and confirm onboarding settings |
| `secretary_context` | List, show, update or revoke expiring advisory context |
| `secretary_responsibility` | Manage an accepted commitment |
| `secretary_propose_notice` | Queue one bounded notice or inspect the budget and pending observations. Acknowledge observations by exact revision |
| `secretary_followup` | File and manage follow-ups in the foreground, or file agent watches and check due work in the portal |
| `secretary_draft` | Stage a draft in the portal for foreground review. Approval records the decision without executing it |
| `secretary_guidance` | List existing guidance or propose closing or reopening a topic for owner confirmation |
| `secretary_acknowledge` | Apply an exact foreground `done`, `later` or `stop` reply |
| `secretary_discovery_search` | Search using a general public phrase once per attested owned portal run |
| `secretary_adopt_source` | With discovery active, adopt an eligible public URL using a receipt issued by the plugin within the profile's trust boundary |
| `secretary_review_sources` | List leases that need review in pages of up to ten. Pass `next_cursor` as `cursor` for the next page |
| `secretary_renew_source` | With discovery active, renew or revive a reviewable source with fresh dated evidence in an owned portal run |
| `secretary_interest` | Keep or dismiss an existing interest on an explicit private foreground owner request. Thanks, silence, a snooze or a question that only asks about the interest leave a pin unchanged. An explicit request can be phrased as a question. The tool refuses ambiguous targets |

`secretary_acknowledge` writes only from an attested foreground turn of your profile; it refuses scheduled runs, delegated children and replayed transcripts.

For `secretary_discovery_search`, the secretary's discovery searches are journaled before dispatch. The search provider receives the sanitized query. Native tool activity and the monitoring lane's separate adaptive searches fall outside this guarantee. The plugin's provenance checks cannot certify a link from the private share alone. The owner can still name the link as a source. [Public coverage and source leases](docs/public-coverage.md#portal-discovery-and-source-leases).

## Settings

Settings live in the Desktop plugin page and in validated configuration (`hermes secretary configure show`). The controls cover delivery, sources, cadence, model routing and preparation scopes. Source checks are off by default. An empty public source list supplies no configured feeds. Invalid values are rejected, and an explicit empty value stays distinct from an unset one.

The read-only Discovery panel shows the mode, up to five pinned interest labels with a remainder count, active and lapsed lease counts, and recent search receipts. The active count includes owner pins. Verified seed health requires a successful read.

## What it will not do

- Its collectors read only sources you enabled and scoped.
- Approving a draft never executes it. A draft records intent; approval records your decision; nothing is sent, booked or changed. The scheduled agent keeps your profile's ordinary tools and permissions, so a draft is a record, not a sandbox.
- It does not create a second memory, permission system or approval path.
- It does not claim coverage it did not achieve.

## Limits worth knowing

- **The delivery ledger is not a receipt.** A row means a notice was handed to Hermes; rows stay `emitted-unconfirmed`. Confirm a destination with a test message through your usual channel.
- **Local-only is not offline.** No external notification is sent, but enabled public checks still contact sites, and judgment uses the provider you configured.
- **Closure matches labels or keys**, so a reworded paraphrase may still arrive.

## Data and upgrades

Runtime state lives in the profile's `plugin-data/hermes-proactive-secretary/` and includes configuration, preferences, reminders, follow-ups, ledgers and drafts. `disable` preserves it. On upgrade, the plugin can import saved legacy topic labels as owner pins. Review the [installation and upgrade guide](docs/INSTALLATION.md).

## Uninstall and reinstall

```bash
hermes secretary uninstall
hermes plugins remove hermes-proactive-secretary
```

`uninstall` pauses collection and delivery, removes the jobs it has recorded (monitoring and reminders, plus the portal and preparation jobs if present) and its runner scripts. `plugins remove` deletes only the code; run it second, because a missing plugin cannot remove its cron entries.

Data survives unless you pass `--purge` to `uninstall`. Reinstall with `--ref <commit>`, run `setup`, and check status: a preserved pause survives, so resume deliberately. Reinstalling does not re-verify delivery; `setup` reports the target as unverified, so confirm with one test notice.

## Check that it works

Run `hermes secretary doctor`, then `hermes secretary status` for jobs, last run, coverage and `configured_model_calls_allowed`. `hermes secretary self-test` runs offline checks; `hermes secretary run-once --fixture healthy_empty` proves only that nothing was emitted. `hermes secretary deliveries --since <timestamp>` lists what was handed to Hermes. Send one test notice to the destination you intend and confirm it arrives; that, not the ledger, is proof of delivery.
