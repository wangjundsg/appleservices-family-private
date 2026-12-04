# Apple second-round backend contract

The embedded host owns authentication, CSRF, automatic onboarding, interface login,
production, allocation and deployment. This module does not start real registrations
or change accounts on installation. Existing `ManualStart` semantics remain unchanged.

## Creation and concurrency

`POST /api/workbench/batches` retains `requestKey`, `kind`, `count`, `accounts` and
`forwardAfterActivation`. For `kind:create`, optional `concurrency` (integer 1–4),
`phoneCountries`, `mailWarehouses`, `proxyNodeId` override only that batch. Countries
use the existing `{provider,service,id,iso}` schema. An empty `proxyNodeId` selects
the configured local proxy. Omitted values use the saved profile; the default
concurrency and all old snapshots remain 1. Replaying a request key with changed
selections fails. Profile and credential changes do not drift admitted work.

Only creation tasks in the same batch overlap. SQLite transactions reserve up to
four unique execution slots; other task kinds and different batches remain
exclusive. Each Chrome launch has a separate context/process and executor directory;
mail/phone ownership, callback manifests and proxy leases remain task-bound.
Native handoff operations queue through the existing shared device startup gate.
Cancellation while waiting does not write an operation intent. Fresh authentication,
SMS limits, unknown-write readback, account identity and subprocess IPv4 policies
are retained. Chrome remains the engine; Forge is not introduced.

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

`GET /api/workbench/capabilities` reports Chrome, automatic activation, concurrency
bounds, US registration, US/CN specified family batches (six members), US automatic
candidates and the retained CN organizer sync/payment-confirmation workflow.

`POST /api/workbench/family-preview` accepts `{accounts:[...]}` or `{automatic:true}`.
It returns region, cached eligibility/reason/time, groupsByRegion and
requiresLivePreflight. It performs no family, subscription or task mutation. The
existing executor revalidates live capabilities before writing; a preview is not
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
