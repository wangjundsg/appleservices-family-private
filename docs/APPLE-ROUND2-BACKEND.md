# Apple second-round backend contract

The embedded host owns authentication, CSRF, automatic onboarding, interface login,
production, allocation and deployment. This module does not start real registrations
or change accounts on installation. Existing `ManualStart` semantics remain unchanged.

## Creation and concurrency

`POST /api/workbench/batches` retains `requestKey`, `kind`, `count`, `accounts` and
`forwardAfterActivation`. For `kind:create`, optional `concurrency` (integer 1–4),
`phoneCountries`, `mailWarehouses`, `proxyNodeId`, `browserMode` (`forge` or `local`)
override only that batch. Countries
use the existing `{provider,service,id,iso}` schema. An empty `proxyNodeId` selects
the configured local proxy. Omitted values use the saved profile; the default
concurrency and all old snapshots remain 1. Replaying a request key with changed
selections fails. Profile and credential changes do not drift admitted work.

Only creation tasks in the same batch overlap. SQLite transactions reserve up to
four unique execution slots; other task kinds and different batches remain
exclusive. Each browser has a separate context/process and executor directory;
mail/phone ownership, callback manifests and proxy leases remain task-bound.
Native handoff operations queue through the existing shared device startup gate.
Cancellation while waiting does not write an operation intent. Fresh authentication,
SMS limits, unknown-write readback, account identity and subprocess IPv4 policies
are retained. Forge and Chrome use the same scheduler, filling, CAPTCHA, email/SMS
waiting/resend/replacement, failure classification, terms and activation handoff.
Only launch/attachment and engine-owned fingerprint/network setup differ. Old
snapshots retain their engine and concurrency; no historical tasks are resumed.

New profiles default to Forge. Existing saved Chrome defaults remain unchanged;
initialization imports missing Forge settings from existing registration settings
without rewriting prior snapshots. `profile.forge` contains `api`, `workspaceId`,
`projectId`, `locale`, `timeZone` and private `token`. Public responses omit token
and expose `tokenConfigured`; an empty token on save retains the saved value.
The local API is normalized to loopback. Missing tenant credentials fail admission,
and an unavailable local API fails before resource purchases. Capability is not
proof of tenant authentication or actual registration capacity.

Forge retains its own UA/platform/GPU/screen and supplied locale/timezone. CDP
attaches to its existing context; a missing context is an error, never a replacement
context with Chrome defaults. The existing browser preflight reads back locale,
timezone/platform and the US account egress. No fingerprint scripts are injected.
Both engines now use the same two-minute + one resend + two-minute verification
windows, bounded by the original phone lease and existing per-resource budgets.

Forge proxy leases use isolated authenticated Mihomo SOCKS5 mixed ports, preserving
the selected subscription node or local HTTP/HTTPS/SOCKS5 upstream. No global
selector, TUN, system DNS, IPv6 or Clash settings change. The upstream conversion
uses the documented [HTTP](https://wiki.metacubex.one/en/config/proxies/http/)
and [SOCKS](https://wiki.metacubex.one/en/config/proxies/socks/) node formats.

`forge_leases` reserves directory and CDP-port ownership across tasks. A durable
create intent precedes the Forge API call. Ambiguous creation is never replayed;
directory/port collisions quarantine the task before driving or closing another
browser. Cleanup only acts on the matching task/attempt/API/workspace identity.
Confirmed deletion releases ownership. Existing pipeline cleanup can reconcile a
known owned directory; unknown creation or quarantined resources require operator
readback. Offline restore refuses unresolved Forge resources. Activation recovery
continues to use fresh GSA and the existing identity, not another registration.

Runner slot zero retains `.workbench-runner.lock`; slots 1–3 add corresponding
numbered locks. Recovery and offline restore acquire every slot. Interrupted work
becomes `needs_review`, never an automatic duplicate registration. Restore clears
execution reservations with its existing task reconciliation. Embedded shutdown
tracks all admitted tasks and subprocesses before releasing owner ownership.

Schema migration replaces `one_running_task` with `execution_slots`. Deploy Go and
Python together under the coordinator's serialized window. Before rolling back to
a serial binary, drain/confirm all runners have stopped; old Python recreates the
single-running index and cannot open a database with multiple running rows.
Do not remove lock files or relaunch an ambiguous operation to make rollback pass.
The bound 4 is a scheduling guard, not measured Apple registration capacity.

## Production bridge and account information

`ProductionAccounts(ctx) ([]ProductionAccount,error)` returns ID, AppleID, Region,
FamilyRole, FamilyStale, Entitlement, EntitlementSource, EntitlementCheckedAt,
DefaultInterfaces, Ready, Reason, DeviceCodeReady, Phone, DeviceName,
RegistrationMethod, BrowserMode, RegistrationProxy, RegistrationEgress and ObservedExit.
It reads saved evidence; it does not authenticate or request device codes.

Entitlement is `active`, `none`, `stale` or `unknown`. A fresh account-bound quota
with PaidBytes proves paid entitlement independently of family membership. Shared
entitlement additionally requires fresh real family sharing participation. Protected
or unactivated accounts are not ready. Ready is Apple eligibility, **not** proof of
successful host interface login or allocation eligibility. Refresh stale evidence
through the existing verify/account-check workflow. DeviceCodeReady is separate.

First-use defaults are organizer → `icloud_web,apple_account`, member → `icloud_web`,
and independent paid account without a family → both. Actual FamilyRole stays `none`
for an independent account. The host persists manual new/old/both selection and
must not overwrite it with these defaults. Missing management forwarding does not
invalidate paid entitlement; host allocation still requires its own receiving proof.

`ProductionPassword(ctx,workspace,appleID) (string,error)` is host-only and retrieves
saved credentials after workspace/email, activation, protection and registration
ownership checks. It permits any family role and does not depend on forwarding or
legacy manual handoff. The authenticated host authorizes its use. Existing Password
and ReadyAccounts retain legacy authorization behavior. No generic HTTP password
bridge is added. `DeviceCode` remains the independent device-code API.

The host owns the first onboarding intent, DSID proof from actual authentication,
stable mapping and versioned login receipts. ProductionAccounts does not create those
records. Existing ReadForwarding remains proof for confirmed local forwarding
operations, not a prerequisite for this separate production bridge.

Existing authenticated `/api/workbench/accounts` provides management password and
metadata; responses remain `no-store`. It now includes `production` eligibility and
`metadata.registrationMethod`. Passwords/codes must never enter logs or persistent
browser storage. Fetch live device codes on demand, not in bulk list polling.

## Resources and family capability

`GET /api/workbench/capabilities` reports `registrationEngine:forge`,
`registrationEngines:[forge,chrome]`, `registrationDefault:forge`,
`browserModes:[forge,local]`, automatic activation, concurrency
bounds, US registration, US/CN specified family batches (six members), US automatic
candidates and the retained CN organizer sync/payment-confirmation workflow.

`POST /api/workbench/family-preview` accepts `{accounts:[...]}` or `{automatic:true}`.
It returns region, cached eligibility/reason/time, groupsByRegion and
requiresLivePreflight. It performs no family, subscription or task mutation. The
preview also excludes existing local family reservations and active account tasks.
The existing executor revalidates live capabilities before writing; a preview is not
a purchase authorization. CN payment, gift cards, automatic terms, old task inputs
and existing organizer synchronization remain on their original routes.

`POST /api/workbench/catalog` with `{action:"displayCatalog"}` returns countries,
mailboxes, exchangeRate, errors and checkedAt. Countries have Chinese names;
originalPrice/originalCurrency and inventory are retained. priceUsd is an original
USD provider quote or a conversion using the existing provider displayRate endpoint
with source/update time and 48-hour validity. If that rate is unavailable, VND rows
have null priceUsd; the host must show unavailable USD pricing rather than relabel
VND. Partial provider errors do not hide successful inventories. All catalog actions
are read-only, and existing actions remain compatible.

## Host-triggered forwarding replacement

`QueueForwarding(ctx,workspaceID,requestKey,expectedOperation,expectedAddress)`
returns `(taskID,error)`. The host authorizes the failed binding/version; this
host-only facade queues `provider:auto` and freezes the expected operation/address.
Stable request keys (8–200 characters) replay the same task even after it starts;
changing identity or expected binding conflicts. No list request queues work.

Explicit replacements exclude all reserved/historical addresses and the current
Apple forwarding target. Healthy Outlook selection retains Graph/ready/ok,
unoccupied, unreserved and dependency checks; domains remain alternate candidates.
The old binding stays confirmed until the replacement is read back. The binding
schema no longer restricts an account to one historical mailbox per provider;
address uniqueness and history references remain intact.

Before provisioning and again before preparation, the task checks the host's
current receipt and Apple's selected address. Drift stops with `forward_superseded`
(state `stopped`, no automatic retry). Its own matching preparing/active receipt
resumes the original task. Existing prepare/drain, verification, switch, readback
and commit remain in use. Unknown prior writes require readback before a new task.

**Integration gate:** prepare POST `/api/v1/accounts/{id}/receipt` sends
`expected_operation` and `expected_address`. The host must compare these atomically
inside DrainExternalReceipt before a new drain, allow the exact already-started
drain to resume, and return `external_receipt_superseded` on mismatch. Apple maps
that to `forward_superseded`. A preliminary GET alone cannot close this race.
Deploy the host implementation and this module together. 50694 receives the
original binding body; these preconditions apply only to the authoritative host.
