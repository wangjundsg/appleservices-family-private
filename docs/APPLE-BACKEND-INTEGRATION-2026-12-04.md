# Apple backend integration contract

Status: implemented and isolated-tested; deployment belongs to the 8788 coordinator.

## Embedding and ownership

Import `github.com/Laky-64/appleservices/backend` with Go 1.26. Keep this module as a dependency; do not copy its repository into 8788. Preserve the root LICENSE/Required Notice and dependency notices, including `internal/sap/LICENSE`.

`backend.New(config, callbackURL)` initializes without listening or starting jobs. Config aliases the existing dashboard config: `Dir`, `RepoRoot`, `Worker`, `Library`, `Python`, and `MacPushSetup` retain their original absolute paths. Purchase/subscription switches remain explicit. `ManualStart` preserves its existing meaning: it suppresses registration/family maintenance, not workbench dispatch.

Mount `Handler()` behind the host's authentication and CSRF checks using `http.StripPrefix`. It accepts the existing `/api/*` routes and rejects HTML, mail-bridge credential endpoints, and runner handoffs. For example `/api/apple-engine/api/workbench/...` strips `/api/apple-engine`.

Set callbackURL to `http://127.0.0.1:8788/internal/apple` and mount `CallbackHandler()` through `http.StripPrefix("/internal/apple", ...)`. Only private POST `/api/register/{reg-id}/handoff` requests with the engine token, matching Host and no Origin are accepted. The token remains in existing private runner manifests; do not expose it to the browser. This callback mount must remain reachable during draining.

Run `Run(ctx)` once. `Close(ctx)` stops new admission, cancels scheduler work, waits for admitted requests and existing registration/recovery runners, then closes callbacks and releases `.apple-backend-owner.lock`. A Close timeout leaves ownership held. Keep the host HTTP server alive until Close succeeds. Persistent device helpers remain separately managed and are not killed by this lifecycle.

The old standalone dashboard remains supported and shares the owner lock. Older deployed binaries do not know this new lock: the deployment window must stop and verify the old 18741 process before starting the embedded owner. Do not run both against the same state directory. A crashed external runner requires the existing operation/readback recovery; do not delete its lock merely because observation timed out.

## Host-only device and forwarding methods

* `ReadyAccounts(ctx) ([]DeviceAccount, error)`: fields ID, AppleID, Ready, FamilyRole, Reason; preserves manual handoff authorization and existing eligibility.
* `Password(ctx, workspaceID, appleID) (string, error)`: checks identity and eligibility before and after private credential retrieval. Never log the result or expose this function through a generic HTTP bridge.
* `DeviceCode(ctx, workspaceID, appleID) (string, error)`: original independent local OTP provider, including online worker support. No mail OTP or activation/relogin fallback.
* `ReadForwarding(ctx, workspaceID, operation) (ForwardingReadback, error)`: validates the latest confirmed ledger operation, performs a fresh Apple HME List using the saved session, requires the selected address to match, then rechecks the ledger. It does not authenticate, send codes or mutate forwarding. Returns workspace_id, account_id, apple_id, operation, provider, address, observed, observed_at and a host-only DSID field excluded from JSON. DSID comes from the same account-bound client whose Apple List succeeded; no identity is returned on read failure. The host can atomically fix an initially empty mapping identity with this proof before manual pool onboarding, rejecting any later conflict. The 8788 caller must match all identity/operation/target fields and enforce freshness.

The executor order is final Apple List → local `forward_confirm` (binding/history transaction) → 8788 receipt commit → 50694 binding commit. Therefore the host readback callback can observe a confirmed local operation before remote commit; there is no circular dependency. Client-supplied commit values never replace an Apple observation.

## Mapping, allocation, and recovery

`POST /api/v1/apple-resource-mappings` receives workspace_id/apple_id and returns stable account_id plus admission. Apple stores this separately in `forwarding_resource_mappings`; it never fabricates `mail_handoffs.imported`. Mapping creation does not enable the pool. Conflicting identity/source responses are rejected.

Both receipt prepares must succeed before the Apple contact/switch writes. 8788 account/scan busy and 50694 `forward_business_tasks_active` persist waiting on the same task. Existing unknown writes become needs_review and require readback. All mutation dispatches require the current attempt ID; stale confirmations cannot replace newer history. Bindings and old addresses remain reserved and historical mappings remain available to their owners.

`provider:auto` balances Outlook and two configured domains by persisted allocation counts, rotating ties; Outlook shortages are shared by the domains. Only ready Graph inventory is considered, with protection dependency and occupied/reserved filters. Address uniqueness is enforced in the Apple ledger; the coordinator owns the corresponding global 8788 mapping constraint. Inventory must exclude unrelated exclusive consumers if they are introduced. Existing task/account bindings take priority over ratios; provider outages do not allocate a replacement.

New create/activate API batches default `forwardAfterActivation:true`; explicit false defers configuration. Success atomically records an automatic-forwarding intent. Maintenance schedules it idempotently, with a durable reason if configuration is unavailable. Historical snapshots without this flag are not retroactively acted upon. The existing batch-forwarding entry remains available.

Automatic Apple terms handling remains on the authorized `AuthenticateAndAcceptTerms`/existing CLI paths. Registration defaults to serial; the second-round contract in `APPLE-ROUND2-BACKEND.md` adds bounded, isolated Chrome creation concurrency. Fresh activation recovery, original identities/resources, subprocess IPv4, Chrome/Clash routing, and device OTP separation are preserved.

## Validation and deployment boundary

Isolated coverage includes temporary SQLite mapping/assignment/retry/attempt/history tests; HTTP handler and lifecycle tests; private device bridge and real-readback boundary tests with simulated Apple responses; existing automatic terms tests; and a headless local forwarding UI fixture. These checks do not measure real Apple or Microsoft capacity.

No production account, forwarding target, gift card, purchased resource, live mailbox or service restart is part of this delivery. The coordinator performs the cross-module build, serialized owner switch and any explicitly scoped real-resource validation. Reuse the existing ledger and private account directory; do not duplicate production state.

The task includes the reviewed forwarding implementation that was already present but untracked when integration began, because the new backend depends on its pending-contact persistence, routes and schema. Unrelated dirty files, historical integration patches, runtime data and binaries are excluded from this change.
