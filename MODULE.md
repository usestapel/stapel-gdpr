# stapel-gdpr — MODULE.md

Agent-facing map of this module: what it provides, where it can be extended **without forking**, and what not to do. Use it to classify a desired change as *app-layer override via an extension point* vs *upstream contribution* (see `docs/stdlib-contribution-pipeline.md` and system-design §8.6 in the stapel workspace).

Stapel ground rules apply: modules never import each other; all cross-module communication goes through `stapel_core.comm` (Actions/Functions) or shared primitives in `stapel_core`; all customization must be possible from the host project layer.

## What this module provides

| Capability | Entry points | Notes |
|---|---|---|
| Data export (GDPR Art. 15/20) | `POST user/data-export/{request,status,download}` (`urls.py`), `GDPROrchestrator.request_export/run_export` | Fan-out to all declared data owners; 24 h assembly deadline (partial archive after that, swept hourly), single-use download token (`DOWNLOAD_TTL_HOURS`, POST body only, archive deleted on use), 30-day cooldown per user. Expiry revokes the token at once; the archive key stays on the row (`cleanup_pending`, `cleanup_attempts`, `cleanup_next_attempt_at`) until the store confirms the object deleted or absent — an `exists`/`delete` error is never read as absence. `purge_expired_exports` retries with exponential backoff (15 min doubling, 24 h cap, never gives up); `reconcile_export_store` (daily) deletes only archive-shaped keys (`exports/<uuid4>/export_<id>[_<suffix>].zip`) of a known retired request that no row names — foreign files, malformed keys and keys of live, in-progress or unknown requests are never touched |
| Account closure & deletion (Art. 17) | `POST user/account/{close,cancel-close}`, `GET user/account/close/status`, `GDPROrchestrator.initiate_closure/cancel_closure/execute_deletion` | 30-day grace period; the account is deactivated **through the model** (observers fire) and all sessions are revoked, or the closure is refused; deletion = local `GDPRProvider`s + erasure of the primary `users.User` row + `user.deleted` comm fan-out + per-owner receipts. Because the closure revokes the caller's own session, the 202 carries a signed single-purpose `closure_token` (`X-Closure-Token`) that polls and cancels that one closure without any session — see [Closure flow](#closure-flow--who-holds-a-credential-at-each-step) |
| Server-side closed-account gate | `guards.AccountNotClosed` (on every view here), `guards.AccountClosureGuardMiddleware` (host-wired), `lifecycle.access_state` | Reads the closure row, never `is_active` — setting `is_active` back on the user row cannot reopen an erasing account |
| Subject-scoped erasure (Art. 17) | `POST erasures`, `GET erasures/{id}`, `GET me/erasures`, `GDPROrchestrator.request_erasure` | The account's machine, generalized: a `workspace`/`meeting`/`recording`/`document`/`file` gets the same purge SLA (`ERASURE_SLA_DAYS`), the same one-receipt-per-owner ledger and the same refusal to self-certify. No grace — the host already removed it from the UI. Authorization is the host's `ERASURE_AUTHORIZER`. An `account` is different, see [Erasing an account without a grace period](#erasing-an-account-without-a-grace-period) |
| Erasure intake from another service | `gdpr.erasure.open` (Action), `gdpr.erasure.request` (Function), `stapel_gdpr.client.request_erasure` / `CommErasureClient` | `request_erasure` is an in-process call, and the owner that detects the need (a retention purge, a delete view in another container) cannot reach it. The client helper picks the Function when a comm transport is configured and the orchestrator otherwise, so an owner library points one dotted path at it and works in both deployments. Idempotent on a caller-supplied `idempotency_key`: at-least-once delivery must not mint two erasures for one subject |
| Erasure completeness | `owners.data_owner_report()`, `ErasurePart.receipt_id/deadline`, `checks.py` | An erasure flips to `deleted` only when every owner **claiming that subject type** returned a durable receipt against a registry with no missing/undeclared owners (and, for an account, the primary identity is gone). Silence times out, keeps blocking, and emits `gdpr.erasure.timeout` |
| Data-owner name agreement | `declarations.installed_owner_declarations()`, `gdpr.E009/E010/W011/W012`, `STAPEL_GDPR["DATA_OWNERS_OPT_OUT"]` | The host's inventory is compared with what the **installed libraries** declare (`register_gdpr_owner`, then `GDPRProvider.section`, then the module constants `OWNER`/`SUBJECT_TYPES`). An app label is not an owner name — the `cdn` app owns `media` — and a library the inventory omits is a store no erasure ever waits for, which has no symptom at all |
| Data-owner liveness | `probe_data_owners` (daily), `DataOwnerHealth`, `GET owners/health`, `gdpr.W006` | Owners answer `gdpr.owner.alive` from the *same* subscriber that erases, so an answer proves the erasure path is consumed rather than that a container is deployed. A silent owner is named at boot instead of at the first missed deadline |
| DSAR intake (Art. 12) | `POST/GET dsar`, `PATCH dsar/{id}`, `dsar.create_dsar`, `sweep_dsar_deadlines`, `gdpr.W008` | Authenticated and anonymous-with-captcha intake, automated acknowledgement inside the request (`ack_sent_at` is proof, not an assumption), both statutory clocks, and a wiring step handing erasure to `initiate_closure` and access/portability to `request_export` |
| Subprocessor ledger | `STAPEL_GDPR["SUBPROCESSORS"]`, `SubprocessorObligation`, `subprocessors.record_subprocessor_obligations`, `ErasureRequest.fully_erased_by` | One row per processor per erasure with the date its contractual window closes, so "erased from our systems on X; from every processor by Y" is two queryable dates |
| Timed-out erasure re-drive | `manage.py gdpr_redrive_timeouts [--dry-run] [--subject-type T] [--limit N]`, `GDPROrchestrator.redrive_timed_out` | Resets unanswered parts of TIMEOUT requests, re-emits `gdpr.erasure.requested` (and, once the local work is done, `user.deleted`) under the same correlation id, finalizes on the last receipt. Idempotent: only rows still in TIMEOUT, under a row lock. A late receipt that completes a TIMEOUT request also finalizes it |
| Unfinished account erasure | `process_expired_grace_periods`, `manage.py gdpr_stuck_erasures [--pending \| --redrive CLOSURE_ID [--erase-active-user]]`, `GDPROrchestrator.redrive_closure`, `gdpr.erasure.stuck`, `ACCOUNT_CLOSURE_PROCESSING_ENABLED`, `metrics.py` | A closure left in `deleting` is retried with backoff up to `ERASURE_MAX_ATTEMPTS`, then marked stuck (`erasure_stuck_at`, status unchanged) until an operator re-drives it — see [Unfinished erasures](#unfinished-erasures) |
| Backup restore re-queue | `manage.py gdpr_requeue_after_restore --restored-from <iso> [--dry-run] [--yes] [--confirm-no-later-erasures]` | The one operation that silently undoes a completed erasure. Idempotent by construction: the clone FKs its source and `(origin, source_request)` is unique. Exit code 1 while an account is on file, 2 for a refusal; see [After a backup restore](#after-a-backup-restore) |
| Account identity audit | `manage.py gdpr_audit_account_identity [--ids-only \| --json] [--limit N]` | Read-only: account erasures whose user row still holds an e-mail, phone or user name. Exit codes: `0` nothing listed, `3` at least one. Accounts that "cannot be judged" are counted, not listed, and do not change the code |
| Legal hold (Art. 17(3)) | `LegalHold` model, `LegalHold.is_held(user_id)`; Django admin | Blocks `initiate_closure` and `execute_deletion`; held users skipped by grace-period worker and retention cleanup |
| Re-registration detection | `is_reregistration`, `store_hashes`, `compute_hash` (`reregistration.py`), `ReRegistrationHash` model | One purpose-bound keyed HMAC-SHA256 of normalized email/phone, 24-month retention (`RETENTION = 730 days`); hashes captured automatically before erasure. Rows written around `store_hashes` are `scheme='unverified'`, never match, and are reported by `gdpr.E004` |
| Background workers | `tasks.py`: `run_data_export`, `sweep_pending_exports`, `process_expired_grace_periods`, `check_inactive_accounts`, `run_retention_cleanup`, `purge_expired_exports`, `reconcile_export_store`, `sweep_deletion_deadlines`, `probe_data_owners`, `sweep_dsar_deadlines`; `get_gdpr_beat_schedule()` | Celery tasks when celery is installed (`stapel-gdpr[celery]`), inline `InlineTask`s otherwise; host composes the beat schedule (or cron) explicitly |
| Boot-time configuration checks | `checks.py` (`gdpr.E001/E002/W003/E004/W005/E006/W006/W007/W008/E009/E010/W011/W012/E013/W013/W014/W015/W016/W017/W018/E019/W020/E021/W022/I023/W024/E025/W026/W027/W028/E029`), registered from `apps.ready()` | `manage.py check` fails on a missing/stale data-owner inventory, an owner name no installed library declares (`E009`), an installed owner the inventory omits (`E010`), unverified hash rows, or an export root inside a served root (`E013` — a personal-data archive at an unauthenticated, cacheable URL), and warns on every open escape hatch, every deliberate owner opt-out (`W011`), every subject an owner erases and the host never asks about (`W012`), every owner that stopped answering probes (`W006`), every unacknowledged data-subject request (`W008`), an unnamed export root (`W013` — archives local to whichever process wrote them) peer export slices landing in a served `default_storage` (`W014`), an unwired `AccountClosureGuardMiddleware` (`W015`), and a requested notification type the in-process stapel-notifications does not register (`W016`) |
| Inactivity closure (off by default) | `check_inactive_accounts`, `inactivity.py`, `InactivityWarning`, `INACTIVITY_CLOSURE_ENABLED`, `gdpr.W027/W028/E029` | 12 months without activity → closure (`trigger='inactivity'`), only after a recorded final warning and only where the host measures activity. See [Inactivity closure](#inactivity-closure) |
| Microservices completion consumer | `manage.py consume_gdpr_completions` | Consumes `gdpr.export.completed` / `gdpr.delete.completed` bus events |

Public API (`stapel_gdpr.__all__`, lazily imported): `LegalHold`, `gdpr_orchestrator`, `gdpr_settings`, `is_reregistration`, `store_hashes`, `access_state`, `is_access_denied`, `data_owner_report`, `AccountClosureGuardMiddleware`. Everything else is internal.

## Extension points (fork-free)

### Settings — `STAPEL_GDPR` namespace (`conf.py`)

`gdpr_settings = AppSettings("STAPEL_GDPR", ...)` (`stapel_core.conf.AppSettings`). Resolution order per key: `settings.STAPEL_GDPR` dict → flat Django setting of the same name → environment variable → default. This module declares **no `import_strings`** keys — its dotted-path seams are the flat settings below.

| Key | Default | What it customizes |
|---|---|---|
| `DATA_OWNERS` | `[]` | **Mandatory inventory.** A map owner → subject types: `{"recordings": ["account", "workspace", "recording"]}`; a value may be a full spec (`{"subject_types", "kind": "local"\|"remote", "timeout_hours"}`). A plain list is still accepted and means `["account"]` for every entry. One `ErasurePart` per owner **claiming the subject**; an empty inventory is a `gdpr.E001` boot error and blocks every `deleted` state. Names must be the ones the libraries declare, not app labels (`gdpr.E009`), and every installed owner must be listed (`gdpr.E010`) |
| `DATA_OWNERS_OPT_OUT` | `[]` | Owner names an **installed** library declares that this deployment deliberately does not ask. Downgrades `gdpr.E010` to `gdpr.W011` for those names — a chosen exemption stays reported at every boot rather than becoming silence |
| `SUBJECT_TYPES` | `["account", "workspace", "meeting", "recording", "document", "file"]` | What an erasure may be opened for. `POST /erasures` refuses anything else, so a typo'd subject cannot become a request no owner can answer |
| `ERASURE_SLA_DAYS` | `30` | Purge SLA: `due_at = requested_at + this`. Accounts keep their cancellable grace on top; entities have none |
| `OWNER_ALIVE_MAX_AGE_HOURS` | `48` | How long a declared owner may go without answering `gdpr.owner.probe` before `gdpr.W006` names it at boot |
| `ERASURE_AUTHORIZER` | `""` (staff only) | Dotted path to `authorize(request, subject_type, subject_key) -> bool` for `POST /erasures`. Only the host knows whether this user owns that recording; an authorizer that cannot be imported, or that raises, refuses |
| `SUBPROCESSORS` | `[]` | Processors and their contractual deletion windows: `[{"name": "openai", "window_days": 30}]`. One `SubprocessorObligation` per entry when an erasure completes; `fully_erased_by` is the max of our `due_at` and theirs |
| `DSAR_STAFF_EMAILS` | `[]` | Where `gdpr.dsar.opened` goes. Empty means nobody is told a request arrived, which is how a 30-day statutory clock is missed |
| `IDENTITY_MIRRORS` | `[]` | Services that keep a copy of the user row, by service name. Each must be a declared owner `identity_mirror:<service>` (`gdpr.E025`). Tells which services stand behind a shared `identity_mirror` owner (`gdpr.W024`). See [Identity mirrors](#identity-mirrors) |
| `DATA_OWNERS_VERSION` | `""` | Stamped onto each closure (`registry_version`) so an audit can tell which inventory certified it. Bump whenever `DATA_OWNERS` or `IDENTITY_MIRRORS` changes, together with it: a new version ends the hold of a mirror that did not say its name |
| `OWNER_TIMEOUT_HOURS` | `24` | Default per-owner receipt deadline; `sweep_deletion_deadlines` flips overdue parts to `timeout`, which keeps blocking `deleted` and emits `gdpr.erasure.timeout` |
| `ERASURE_MAX_ATTEMPTS` | `10` | Failed attempts an account erasure gets before the worker marks it stuck, counted separately for the local work and for silent remote owners. Spaced 15 min doubling to 24 h: ten local failures take about 3.5 days |
| `ERASURE_RETRY_BATCH` | `100` | Unfinished account erasures one worker run takes, oldest first; `0` = no limit |
| `ACCOUNT_CLOSURE_PROCESSING_ENABLED` | `True` | Stop switch for account closures — see [Stopping erasures](#stopping-erasures) |
| `INACTIVITY_CLOSURE_ENABLED` | `False` | Close accounts nobody uses — see [Inactivity closure](#inactivity-closure). Off: the task is not scheduled and does nothing. A value that is not a boolean counts as off (`gdpr.E029`) |
| `INACTIVITY_ACTIVITY_PROVIDER` | `""` (nobody is closed) | Dotted path to `last_activity(user) -> datetime \| None`. `None`: not known, the account is kept |
| `INACTIVITY_CLOSURE_VETO` | `""` (no veto) | Dotted path to `veto(user) -> bool \| str`. A true value, a reason included, keeps the account; so does an exception |
| `SESSION_REVOKER` | `""` (auto-detect) | Dotted path to `revoke(user) -> None`. Unset: stapel-auth's `SessionService.revoke_all`, then a `user.sessions_revoked` subscriber, then a broker transport; with none of those, closure raises `SessionRevocationUnavailable` (HTTP 503) |
| `PRIMARY_IDENTITY_ERASURE` | `"anonymize"` | What happens to the `users.User` row itself: `anonymize` (scrub in place, keep the pk), `delete`, or a dotted path to `erase(user) -> None`. The result is verified — a strategy that leaves email/phone/username intact raises and the closure stays `deleting` |
| `DOWNLOAD_TTL_HOURS` | `24` | Lifetime of the single-use export download token; the archive is deleted on consume or expiry |
| `DOWNLOAD_URL_TEMPLATE` | `"{frontend_url}/privacy/export/#token={token}"` | Where the ready-notification points. Keep the token in the URL **fragment** — a query string lands in access logs, history and `Referer` |
| `REMOTE_DELETION_SERVICES` | `[]` | Legacy pre-registry list; folded into `DATA_OWNERS` as `kind='remote'` entries |
| `REREG_SALT` | `""` (falls back to `SECRET_KEY`) | Key for the purpose-bound re-registration HMAC. Set it once, before any hashes exist |
| `EXPORT_ROOT` | `""` (→ `BASE_DIR/private/gdpr`) | **Private root for personal-data exports — never a served root.** A value inside `MEDIA_ROOT`/`STATIC_ROOT`/`STATICFILES_DIRS` is refused at boot (`gdpr.E013`); unset is `gdpr.W013`, since the default is local to whichever process wrote it. See CONFIG.MD, "Where an export lives" |
| `STAGING_ROOT` | `""` (→ `EXPORT_ROOT/staging`) | Per-directory override for the staging dirs; `gdpr.E013` checks it too |
| `ARCHIVE_ROOT` | `""` (→ `EXPORT_ROOT/exports`) | Per-directory override for the finished ZIPs; `gdpr.E013` checks it too |
| `EXPORT_BUCKET_PREFIX` | `"gdpr/{correlation_id}/"` | Prefix a peer service's `bucket_path` must start with before this service opens the object and copies its bytes into a user's download. Templated over the export's own correlation id, so a peer can only name a key belonging to the export it was asked about. `""` accepts any key (`gdpr.W007`); traversal, absolute and URL-shaped keys are refused either way. Checked at ingest (`mark_part_ready`) **and** at open (`_download_bucket_parts`), so a row written around the orchestrator is not readable either |
| `ALLOW_ERASURE_WITHOUT_RECEIPTS` | `False` | Escape hatch: mark a closure `deleted` without a full set of receipts (recorded as `completeness_waived`, warned about by `gdpr.W003`) |
| `ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION` | `False` | Escape hatch: close accounts with no revocation seam, leaving pre-closure access tokens valid until they expire |
| `ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE` | `False` | Escape hatch: accept that the issuer's user row, in another project, is not erased — see [Where the issuer lives](#where-the-issuer-lives) |

Flat Django settings this module also reads:

| Setting | Read in | Purpose |
|---|---|---|
| `GDPR_PROVIDERS` | `apps.py ready()` | **The dotted-path seam.** List of `GDPRProvider` class paths (e.g. `'stapel_auth.gdpr.AuthGDPRProvider'`) loaded with `import_string` and registered into `stapel_core.gdpr.gdpr_registry` — no compile-time dependency on any service package |
| `GDPR_COLLECTING_SERVICES` | `orchestrator._collecting_services()` | Microservices mode: explicit list of services expected to contribute export parts; falls back to `gdpr_registry.sections` (monolith) |
| `GDPR_EXPORT_ROOT` / `GDPR_STAGING_ROOT` / `GDPR_ARCHIVE_ROOT` | `export_store.py` | Flat equivalents of `EXPORT_ROOT` / `STAGING_ROOT` / `ARCHIVE_ROOT` |
| `STORAGES["stapel_gdpr_exports"]` | `export_store.export_storage()` | The export store when the celery worker and the web process do not share a filesystem. Unset, the module uses a private `FileSystemStorage` rooted at `EXPORT_ROOT` whose `url()` raises |
| `FRONTEND_URL` | `orchestrator._build_download_url` | Base of the download URL in the export-ready notification |

### Erasure parts — how a module/app participates in erasure

This is the key extension point, and since 0.5.0 it is scoped by **subject**,
not fixed to the account.

**Declare what you own, and about whom.** `STAPEL_GDPR["DATA_OWNERS"]` is a map
from owner name to the subject types that owner holds data about:

```python
STAPEL_GDPR = {
    "DATA_OWNERS": {
        "recordings": ["account", "workspace", "meeting", "recording"],
        "docs":       ["account", "workspace", "document"],
        "media":      {"subject_types": ["account", "workspace", "file", "recording"],
                       "kind": "remote", "timeout_hours": 6},
        "billing":    ["account"],
    },
    "DATA_OWNERS_VERSION": "2026-08-23.1",
}
```

An `ErasureRequest` creates one `ErasurePart` per owner that claims its
`subject_type`, so a recording erasure waits for `recordings` and `media` and
never blocks on `billing`. A plain list (`["auth", "profiles"]`) is still
accepted and means `["account"]` for every entry — nothing breaks on the bump.

#### Identity mirrors

A service with `JWT_CREATE_USERS_FROM_TOKEN` on keeps a copy of each user row,
and stapel-core registers the copy as a data owner. **Declare one owner per such
service**, `identity_mirror:<service>`, where `<service>` is its
`STAPEL_SERVICE_NAME`, else its `SERVICE_NAME`, lower case, with `-` for spaces
and underscores:

```python
STAPEL_GDPR = {
    "DATA_OWNERS": {
        "auth": ["account"],
        "identity_mirror:chat": ["account"],
        "identity_mirror:profiles": ["account"],
    },
    "IDENTITY_MIRRORS": ["chat", "profiles"],  # optional cross-check, gdpr.E025
}
```

Two names are shared by several services: the bare `identity_mirror` (what
stapel-core 0.79 and 0.80 send) and `identity_mirror:users`, the app label of
the user model, which every service without either name falls back to. A part
under a shared name is done only when **each** service in `IDENTITY_MIRRORS` has
answered, and never while that list is empty (`gdpr.W024`).

A receipt counts for the service in the owner name, else for the `service` of
the event envelope (`STAPEL_COMM["SERVICE"]`, else `SERVICE_NAME`). Without
either the sender is unknown and the receipt closes nothing. Each receipt is a
`MirrorReceipt` row.

An account erasure is held open, and names the service in `mirror_problems`,
while a service known to mirror is not declared. Known means: listed in
`IDENTITY_MIRRORS`, registered in this process, answering `gdpr.owner.probe`
within `OWNER_ALIVE_MAX_AGE_HOURS`, or having sent a receipt for this erasure
(`gdpr.W026`). The hold is a `MirrorHold` row. `DATA_OWNERS_OPT_OUT` does not
exempt a mirror. A receipt that arrives after completion turns the `outcome` to `incomplete`. **A mirror that is
in none of these is unknown here**: this service cannot read other services'
settings or tables.

The hold of a named service ends when it is a declared owner and its receipt is
here. A sender without a name cannot be matched to a receipt: its hold ends when
`DATA_OWNERS_VERSION` differs from the one it was taken under, and the request is
judged by the present inventory, which may hold it again. Neither time, nor a
timeout, nor a re-drive ends one. A named service that is gone for good is left to
the waiver `ALLOW_ERASURE_WITHOUT_RECEIPTS`, which reports `incomplete`;
`DATA_OWNERS_OPT_OUT` does not cover it. So correct `DATA_OWNERS` **and**
change the version, in one step; open erasures then go on by themselves: the service gets a
part and is asked, and a receipt it already sent counts. A closure that is
already stuck needs `--redrive`.

`manage.py gdpr_audit_mirror_receipts` (read-only) lists completed account
erasures without a receipt from every known mirror. Those that completed before
the mirror first answered here are only counted (`--include-before-arrival`).
Exit codes: `0` nothing listed; `3` the main list has entries; `4` only the
section with an unknown arrival has.

Three ways to participate, all fork-free:

1. **In-process provider (monolith).** Implement `stapel_core.gdpr.GDPRProvider` in your app (`section`, `export(user_id)`, `delete(user_id)`, `anonymize(user_id)`; override `export_to_staging` for binary files) and list its dotted path in `GDPR_PROVIDERS`. The orchestrator runs `anonymize()` then `delete()` for every registered provider during an account erasure, and `export_to_staging()` during exports. An erasure is only marked complete if every provider succeeded — a raised exception keeps it in `erasing` and the worker retries it. **`anonymize()` and `delete()` must be idempotent**: a provider that finished has a receipt and is skipped, one that did not is run again from `anonymize()`. Declare the provider's `section` in `DATA_OWNERS` too: a registered provider the inventory does not list is a stale inventory (`gdpr.E002`) and blocks completeness. In-process providers are account-scoped by construction; an owner that also holds entity data participates through (2).
2. **Comm subscriber + confirmation (any transport).** Subscribe `@on_action("gdpr.erasure.requested")` in your module, erase the slice named by `subject_type`/`subject_key` (plus `workspace_id` where you partition by it), then `emit("gdpr.section.erased", {"correlation_id", "owner", "subject_type", "subject_key", "receipt_id", "counts"})` echoing the `correlation_id` you received. `receipt_id` is your own durable proof (job id, tombstone id) and is stored on the part; `counts` is what you actually removed. **Answer `gdpr.owner.probe` with `gdpr.owner.alive {owner, subject_types}` from the same subscriber** — that is what makes "alive" evidence the erasure path is consumed rather than that a container is running, and it is what `gdpr.W006` and `GET /owners/health` read. Handlers must be idempotent — delivery is at-least-once. (`user.deleted` still fires for account erasures until 0.6.0; new subscribers should use `gdpr.erasure.requested`.)
3. **Remote service (microservices).** Subclass `stapel_core.gdpr.GDPRServiceConsumerCommand` (set `gdpr_service_name`, implement `get_gdpr_provider()`); it consumes `gdpr.export.requested` / `gdpr.delete.requested`, uploads exports to object storage, and publishes `gdpr.export.completed` / `gdpr.delete.completed`. List the service in `GDPR_COLLECTING_SERVICES`. Export parts can alternatively be reported over HTTP: `POST internal/export/<request_id>/part-ready` (service auth required).

**Asking for an entity erasure.** After your own soft-delete succeeds, call
`POST /gdpr/api/v1/erasures {subject_type, subject_key, workspace_id?}` (or
`gdpr_orchestrator.request_erasure(...)` in-process). The endpoint erases
whatever the caller names, so it consults `ERASURE_AUTHORIZER` — a dotted path
to `authorize(request, subject_type, subject_key) -> bool`. The default is
staff-only and a broken authorizer refuses: only the host knows whether this
user owns that recording, and an ownership check that fails open is worse than
none.

**After an owner outage**, the worker asks the silent owners of an account
erasure again by itself (see [Unfinished erasures](#unfinished-erasures)).
Entity erasures the deadline sweep moved to TIMEOUT stay
there until `manage.py gdpr_redrive_timeouts` asks their silent owners again
(`--dry-run` prints counts only). Receipts already collected are kept; a run
on a request that has left TIMEOUT does nothing.

A declared owner that listens only to `user.deleted` is reached again **only by
that command**: the worker's re-ask sends `gdpr.erasure.requested` alone.
Subscribe such an owner to `gdpr.erasure.requested`.

#### Erasing an account without a grace period

The user row belongs to no data owner. A closure erases it, and a closure is also
what revokes the sessions, keeps the re-registration hashes and emits
`user.deleted`. So an erasure of an `account` whose row still names a person is
never done beside the closure:

| Call | Active, names a person | Inactive, names a person | Erased, no row here, or a guest |
|---|---|---|---|
| `request_erasure("account", id)`: `gdpr_orchestrator`, `client`, the Function `gdpr.erasure.request`, the Action `gdpr.erasure.open` | **Refused: `account_active`**. With `close_active_account=True`: as an inactive one | **Closed at once, without a grace period**: deactivated, sessions revoked, owners asked, identity erased. It cannot be cancelled | The owners are asked, nothing is closed |
| the same with `source_request` (a re-drive) | the same | the same | the same |
| `gdpr_requeue_after_restore` | Listed; closed with `--yes` | the same | the same |
| `POST /erasures` | 400 `error.400.gdpr.unknown_subject_type`: a user closes their own account with `POST /user/account/close`, staff uses a DSAR or `initiate_closure` | the same 400 | The owners are asked |

The calls raise `ValueError`: `account_active`; `legal_hold`, also for an erased
account; `closure_already_pending` when an open closure is going to erase it. The
Action logs that and drops the message. While
`ACCOUNT_CLOSURE_PROCESSING_ENABLED` is off the account is deactivated and the
request waits in `queued`.

**Before passing `close_active_account`, look at the account.** `last_login` helps
only one way: a recent one shows that the account is used, an old or empty one
shows nothing, because it is stamped on sign-in and not when a token is refreshed.

**A guest** here is a row with `is_anonymous`, the user name `create_anonymous_user`
gave it, and nothing in the other fields of stapel-core's `IDENTITY_FIELDS`. It
names nobody: it stays active and can read its own erasure while its access token is
valid. stapel-auth deletes its sessions, so a refresh answers 401. With an e-mail, a
phone, another user name, or for example a first name or an avatar it is an account.

Superusers get no extra protection: `close_active_account` and `--yes` close them
like anybody else.

An account erasure completes only when the user row, **read at that moment**,
holds nothing in e-mail, phone and user name but the tombstone, or exactly what
its closure left there. The closure records that as keyed hashes
(`identity_placeholder`), so it also works for a host's own
`PRIMARY_IDENTITY_ERASURE` callable. Such a callable must not leave any of the
earlier values in any of the three fields; if it does, its changes are rolled back
and the attempt fails. Whole values are compared: text without regard to case and
outer spaces, a phone by its digits with or without a leading `+` and by the user
model's `normalize_phone`. The national form and the `00` form of an international
number are not recognised as the same number.

**The callable has to write values that contain nothing of the original**, for
example ones derived from the primary key. `<email>.deleted`, `deleted-<username>`, a
plus-tag, a kept local part or a phone inside another string is accepted as erased,
and the audit does not list it. The other identity fields (`first_name`,
`last_name`, `bio`, ...) are not measured: clear them too.

While the row holds the erasure open, its outcome is
`incomplete` and `identity_problem` names the fields.
`ALLOW_ERASURE_WITHOUT_RECEIPTS` does not waive this. An erasure without a closure
(0.10.1 opened such) stays open while the row names a person and is not erased
automatically, because the account may be in use: re-drive it with
`source_request`.

One account has one open closure: `initiate_closure` and these calls lock the user
row. An erased account can neither be closed again (`closure_already_pending`) nor
be reopened by cancelling another closure (`no_active_closure`).

`manage.py gdpr_audit_account_identity` lists the erasures that still have an
identity on the row.

#### After a backup restore

A restore silently undoes completed erasures: the owners' rows are back, and so is
the user row with its e-mail, phone and a working login. **After every restore of
the user database or of a data owner, and before the restored system serves
traffic**, run

```
manage.py gdpr_requeue_after_restore --restored-from <the backup's ISO timestamp>
```

Before anything else is erased on the restored system, see the last point below.

It takes every erasure that completed since the backup (and one day before it) and
opens it again as `origin="restore_requeue"`. Every owner is asked again. A
restored account is closed again as above; an account whose row was not restored is
only asked for. Keep `ACCOUNT_CLOSURE_PROCESSING_ENABLED` on, and let the owners'
consumers run.

| Exit code | Meaning |
|---|---|
| `0` | No account erased since the backup is on file. Owners in other services may not have answered yet: wait until the new requests are `deleted` |
| `1` | At least one is on file, and the message names its newest request: legal hold, open closure, or a failed erasure (`gdpr_stuck_erasures --pending`). Settle it before serving traffic. A `--dry-run` measures the same |
| `2` | Refused, nothing was written: active accounts without `--yes`, no erasure on record after the backup, or an unreadable timestamp |

- **Active accounts.** A restore brings the rows back active, so this is the normal
  case. The command prints how many of the accounts are active and the
  `last_login` of each, and goes on only with `--yes`. If the system has already
  served traffic, look for accounts in use first; `last_login` alone does not
  tell.
- **`--yes` closes all of them for good, also a live account the restore did not
  bring back**: a guest that was erased and signed up later on the same row looks
  the same as a restored one, here and in `gdpr_audit_account_identity`. If one is
  in the list, do not pass `--yes`: re-drive the others by hand with
  `source_request` and `close_active_account=True`.
- **Repeat it until it exits 0.** Every run reads the user rows, whether or not it
  re-queued something. Run it again when a table was restored later. A re-opened
  erasure that has completed meanwhile is asked for once more; nothing is erased
  twice.
- **It works from the erasure records of this service.** When its own tables were
  restored from the same backup, the erasures completed after the backup are not on
  record any more. The command sees that none is and refuses. **Nothing in the
  database can tell which accounts they were: a record of erased ids outside it is
  the only source.** So export `subject_type`, `subject_key`, `workspace_id` and
  `completed_at` of recent `ErasureRequest` rows from the old database BEFORE
  overwriting it, or keep them outside all the time, for example from
  `user.deleted`. Then call `request_erasure` for each one completed after the
  backup, with `close_active_account=True` for an account. Without such a record
  the accounts stay on file and nobody can list them.
  If there really was no erasure after the backup, pass
  `--confirm-no-later-erasures`. The refusal works only until some erasure
  completes after the restore, so run the command first.

`LegalHold` is app-layer usable as-is: `LegalHold.objects.create(user_id=..., reason=..., created_by=...)` blocks closure/deletion; setting `released_at` releases it. `ReRegistrationHash` is written automatically before erasure; auth flows call `is_reregistration(email=..., phone=...)` at signup.

### Events & functions (comm surface)

Comm **Actions emitted** (transactional outbox, at-least-once; schemas in `schemas/emits/`):

| Action | Payload | When |
|---|---|---|
| `user.deletion_initiated` | `user_id`, `trigger` (`manual`\|`inactivity`\|`platform`), `grace_ends_at` | `initiate_closure` — grace period starts, account deactivated |
| `user.deletion_cancelled` | `user_id`, `cancelled_at`, `trigger` | `cancel_closure` — the closure was stopped inside its grace period; lift every reversible reaction taken on `user.deletion_initiated` |
| `gdpr.erasure.requested` | `request_id`, `correlation_id`, `subject_type`, `subject_key`, `workspace_id`, `requested_by`, `origin`, `due_at` | Every new erasure, account included — the action owner libraries subscribe to |
| `gdpr.erasure.timeout` | `request_id`, `correlation_id`, `subject_type`, `subject_key`, `owners`, `due_at` | `sweep_deletion_deadlines` — at least one owner never confirmed, so the request cannot be certified. Subscribe to alert |
| `gdpr.erasure.stuck` | `closure_id`, `correlation_id`, `attempts`, `last_error`, `stuck_at` | An account erasure stopped and will not go on without an operator. Once per transition, again if a re-driven one gets stuck again. No user id. **Subscribe to page somebody**: it is an unmet erasure obligation |
| `gdpr.owner.probe` | `correlation_id` | `probe_data_owners` (daily) — answer with `gdpr.owner.alive` from your erasure subscriber |
| `gdpr.dsar.overdue` | `dsar_id`, `kind`, `channel`, `state`, `deadline`, `due_at`, `received_at` | `sweep_dsar_deadlines` — a statutory clock was missed, once per deadline per request |
| `user.deleted` | `user_id`, `correlation_id`, `trigger` | `execute_deletion`, once automatically, when the local work is done. The worker's re-ask does not repeat it; `gdpr_redrive_timeouts` does. **deprecated since 0.5.0, removed in 0.6.0**: use `gdpr.erasure.requested`, which carries the subject pair this cannot express |
| `user.sessions_revoked` | `user_id`, `reason` | `initiate_closure` — a remote auth service must revoke its own sessions/access JTIs for this user |

Comm **Actions consumed** (`actions.py`):

| Action | Payload (schema-validated) | Handler |
|---|---|---|
| `gdpr.section.erased` | `correlation_id`, `owner` (or the older `service`), `subject_type`, `subject_key`, `receipt_id`, `counts` (all optional but `correlation_id`) | `handle_section_erased` → stores the receipt on the matching `ErasurePart`, finalizes the request when every claiming owner has one. A receipt from an `identity_mirror` owner counts for the service that sent it |
| `gdpr.owner.alive` | `owner`, `subject_types`, `correlation_id` (optional) | `handle_owner_alive` → stamps `DataOwnerHealth`, which `gdpr.W006` and `GET owners/health` read |
| `gdpr.erasure.open` | `subject_type`, `subject_key`, `workspace_id?`, `requested_by?`, `origin?`, `idempotency_key?` (schema in `schemas/consumes/`) | `handle_erasure_open` → `request_erasure`. Fire-and-forget intake for a service that cannot import the orchestrator. Idempotent on `idempotency_key`; a malformed or unknown-subject payload is logged and dropped, never retried forever |

Comm **Functions provided** (`functions.py`, schemas in `schemas/functions/`):

| Function | Payload | Answers |
|---|---|---|
| `gdpr.erasure.request` | Same as `gdpr.erasure.open` | `{request_id, due_at, state}` — the synchronous door, for a caller that must record the id or show a deadline right away. Same idempotency: a repeat of the key answers with the request that already exists |

Comm **Functions called**: none.

### Opening an erasure from another service

`gdpr_orchestrator.request_erasure(...)` is an **in-process** call. In a fleet
the owner that detects the need is almost never the service running this
module — stapel-recordings' `purge_soft_deleted_recordings`, a host's delete
view in another container — and "import the orchestrator" has no remote form:
it works in the monolith and fails the day the two are split, which is exactly
when an owner starts deleting its own rows outside the receipts ledger.

Since 0.5.1 there are three doors, and an owner library needs to know about
only the last one:

| Door | Reach for it when |
|---|---|
| `gdpr.erasure.open` (Action) | You only need the erasure to happen. `emit("gdpr.erasure.open", {...})` and carry on |
| `gdpr.erasure.request` (Function) | You need `request_id` / `due_at` back — to link your own row to the erasure, or to render "pending deletion until X" immediately |
| `stapel_gdpr.client.request_erasure(...)` | Always, from library code. It picks between the two by deployment so the calling module has no transport opinion at all |

```python
from stapel_gdpr.client import request_erasure

result = request_erasure(
    "recording", str(recording.id),
    workspace_id=str(recording.workspace_id),
    idempotency_key=f"purge:recording:{recording.id}",
)
result["request_id"], result["due_at"], result["state"]
```

The rule: **the Function when `STAPEL_COMM["FUNCTION_TRANSPORT"]` is
configured, the in-process orchestrator otherwise.** At the default
`"inprocess"` there is no RPC to make — either this process has the
orchestrator or nobody does.

**Always pass `idempotency_key` from anything that can ask twice** (a retry, a
daily sweep, an at-least-once redelivery). Same key = same request: the row
that already exists comes back, with no second set of receipt slots and no
second `gdpr.erasure.requested` restarting every owner's deadline clock. An
un-keyed retry is a second erasure of one subject, and one of the two will
never be completed by anybody. The key is unique across erasures, so scope it
to the caller (`"purge:recording:<id>"`, not `"<id>"`).

**Wiring an owner library's seam.** An owner that exposes a dotted-path
erasure-client seam — stapel-recordings' `STAPEL_RECORDINGS["ERASURE_CLIENT"]`
is the reference shape — points it at:

```python
STAPEL_RECORDINGS = {"ERASURE_CLIENT": "stapel_gdpr.client.CommErasureClient"}
```

`CommErasureClient` is duck-typed against that seam (`available()`,
`has_open_erasure()`, `request_erasure()`) rather than subclassing the owner's
ABC — modules never import each other, and this module must not become a
dependency of the modules that report to it. Unlike an owner's own default
client it works in **both** deployments. It derives the idempotency key from
the subject (`owner:<subject_type>:<subject_key>`), so a sweep that re-asks
daily still opens exactly one erasure. Over a transport `has_open_erasure`
answers `False` — there is no read Function for that question, and the key is
what actually prevents the duplicate; the visible difference is a counter, not
a second request. Override `idempotency_key()` or `key_prefix` to scope it
differently.

**Bus events** (microservices mode, constants in `stapel_core.gdpr`): publishes `gdpr.export.requested`; consumes `gdpr.export.completed` and `gdpr.delete.completed` via `manage.py consume_gdpr_completions`. (`_publish_delete_requested` for `gdpr.delete.requested` exists but is not on any current code path — deletion fan-out goes through the `user.deleted` comm action.)

**Notifications requested** (customize templates in the host's notifications setup, not here): `gdpr.export_ready`, `gdpr.inactivity_warning`, `gdpr.inactivity_closed`, `gdpr.dsar.received` (the acknowledgement that satisfies the three-business-day clock — `ack_sent_at` is only stamped when this was actually requested), `gdpr.dsar.opened` (to `DSAR_STAFF_EMAILS`) via `stapel_core.notifications.request_notification`.

### Swappable models

None. This module defines no swappable models and takes no FK to the user table — `user_id` is stored as a plain `UUIDField`, and the user is only touched through `django.contrib.auth.get_user_model()` (`lifecycle.set_active`, reading `email`/`phone`, and `lifecycle.erase_identity` at deletion time). Any `AUTH_USER_MODEL` with UUID primary keys works. A host whose user model carries extra personal fields erases them through `PRIMARY_IDENTITY_ERASURE` (dotted path to `erase(user)`) or its own provider — `anonymize` scrubs the framework fields only.

### Serializer seams

All views subclass `GDPRAPIView` (`views.py`), which exposes `request_serializer_class` / `response_serializer_class` class attributes plus `get_request_serializer_class()` / `get_response_serializer_class()` getters. To change a response envelope: subclass the view, swap the class attribute (or override the getter) with your own `StapelDataclassSerializer` over an extended DTO, and mount your subclass in the host project's `urls.py` instead of including `stapel_gdpr.urls`. URL wiring is host-owned; `permission_classes` are ordinary DRF attributes overridable the same way. Serializers are `StapelDataclassSerializer`s over the dataclass DTOs in `dto.py` (`ExportRequestDTO`, `ExportStatusDTO`, `ClosureStatusDTO`).

### Middleware (host-wired)

`stapel_gdpr.guards.AccountClosureGuardMiddleware` refuses every authenticated request of an account in `deleting`/`deleted` with `error.403.gdpr.account_closed`, fleet-wide rather than on this module's endpoints only. Add it to `MIDDLEWARE` **after** the authentication middleware; it costs one indexed query per authenticated request. Grace is deliberately allowed through — cancelling a closure requires logging in. Views that only need the same rule locally use the DRF permission `guards.AccountNotClosed`, which every view in this module already carries.

### Signals

This module defines and sends **no Django signals**. Business milestones travel as comm Actions (table above). In-process hooks for the host project belong to `stapel_core.signals` (none of which are GDPR-specific today); adding a GDPR signal is an upstream contribution.

### Admin categories (`stapel_core.access`)

`@access.ops` (admin-suite AS-5): `DataExportRequest`, `DataExportPart`, `AccountClosureRequest`, `ErasureRequest`, `ErasurePart`, `DataOwnerHealth`, `SubprocessorObligation`, `ReRegistrationHash`. Every one of these is a state machine mutated exclusively by `GDPROrchestrator` (or, for `ReRegistrationHash`, `reregistration.store_hashes` / the retention-cleanup task) — there is no staff-facing review/approve/override action anywhere in `views.py` or `admin.py`. Closure cancellation is user-initiated only (`AccountCancelCloseView`, keyed off the authenticated requester, not a staff action). MODULE.md already documented the anti-pattern above: "Do not flip `AccountClosureRequest.status` or `ErasurePart` rows directly" — `@access.ops` now enforces that at the admin layer (read-only, including for a superuser) instead of only in prose. `ReRegistrationHash` is a dedup/TTL-expiring record (24-month retention, cleaned up by `run_retention_cleanup`), not a credential — `ops`, not `secret` — but `hash_value` is still a hash of PII, so `ReRegistrationHashAdmin.secret_fields = ('hash_value',)` masks it explicitly regardless of category (the same pattern `stapel-core` uses for `session_key`/`session_data` on the `ops`-categorized `Session` admin).

`LegalHold` and `DsarRequest` are left undecorated (implicit `business`). Placing a hold and releasing it (`released_at`) is a real, expected staff/compliance workflow through `LegalHoldAdmin` — see "Placing/releasing legal holds → `LegalHold` ORM/admin" above. `DsarRequest` is the same shape: triaging a data-subject request (state, note, matching it to an account) **is** the staff workflow, and the module ships an authenticated `PATCH dsar/{id}` for exactly that, so the admin is that workflow by another door rather than a hand-edit of a machine's state.

## Anti-patterns (tailored)

- **Do not fork to add a data section to export/deletion.** Implement a `GDPRProvider` in *your* app and list it in `GDPR_PROVIDERS`, or subscribe to `user.deleted` + confirm with `gdpr.section.erased`.
- **Do not import `stapel_gdpr` from another stapel module** (models, orchestrator, anything). Modules never import each other — participate via comm actions and the `stapel_core.gdpr` primitives. (Host *projects* may import the public API: `gdpr_orchestrator`, `LegalHold`, `is_reregistration`, `store_hashes`, `gdpr_settings`.)
- **Do not flip `AccountClosureRequest.status`, `ErasureRequest.state` or `ErasurePart` rows directly.** Completion is confirmed only by emitting `gdpr.section.erased` with the request's `correlation_id`; finalization logic (`_maybe_finalize`) owns the state machine.
- **Do not answer `gdpr.owner.probe` from a separate health subscriber.** Answering from anywhere but the subscriber that handles `gdpr.erasure.requested` turns `alive` back into "a container is running", which is the exact signal that was already available and already useless.
- **Do not hard-delete an entity and skip the erasure request.** A delete nobody receipted cannot be shown as "pending deletion until X", cannot be re-queued after a restore, and leaves every other owner's copy in place.
- **Do not wire a DSAR from an unverified email.** Intake deliberately refuses to act on an anonymous form submission; matching it to an account is a staff decision (`PATCH dsar/{id}` with `user_id`). Automating it makes the endpoint a deletion oracle.
- **Do not erase data on `user.deletion_initiated`.** The grace period can be cancelled; hard-delete only on `user.deleted`. `deletion_initiated` is for reversible reactions (suppress notifications, hide content).
- **Do not write non-idempotent action handlers.** Delivery is at-least-once; every handler must tolerate redelivery.
- **Do not bypass `LegalHold`.** Both `initiate_closure` and `execute_deletion` raise `ValueError('legal_hold')`; scripted deletions must go through the orchestrator, not raw model deletes.
- **Do not keep cleartext email/phone after erasure** and do not roll your own re-registration checks — use `store_hashes` / `is_reregistration`. Writing rows into `ReRegistrationHash` yourself (a bare `sha256(email)` is dictionary-recoverable) lands them as `scheme='unverified'`: never matched, reported by `gdpr.E004`, and purged by `manage.py gdpr_purge_unverified_hashes`.
- **Do not change `REREG_SALT` once hashes exist** — it silently invalidates every stored re-registration hash.
- **Do not treat `is_active` as "is this account closed?"** — it is a plain boolean that an admin form or a script can set, and in a split fleet only this service's own copy. (Tokens do not write it: stapel-core does not sync the account lifecycle from a claim.) Ask `stapel_gdpr.is_access_denied(user_id)` / `access_state(user_id)`, which read the closure row.
- **Do not deactivate a user with `QuerySet.update()`** — raw SQL fires no `pre_save`/`post_save`, so activation observers never run and the deactivation propagates nowhere. `lifecycle.set_active` writes through the instance.
- **Do not put the export download token in a URL** (query string or path): it lands in access logs, browser history and `Referer`. It travels in the POST body, is spent once, and dies with the archive. The same rule holds for `closure_token`, which travels in the `X-Closure-Token` header.
- **Do not drop the `closure_token` from the 202.** It is issued once and never re-issued; a client that discards it has, on a stock Django auth backend, no way to reach the grace period it was just promised — which is the defect 0.5.5 closed.
- **Do not treat `user.deletion_initiated` as final.** Its mirror `user.deletion_cancelled` (since 0.6.0) says the account came back; a consumer that reacts to the first and ignores the second keeps a live user suppressed.

## Closure flow — who holds a credential at each step

The closure revokes the caller's own sessions, so the flow has to hand the
caller something that outlives them. Since 0.5.5 it does.

| Step | Call | Credential the caller holds afterwards |
|---|---|---|
| 1. Close | `POST user/account/close` (session) | Its session is **gone** — `initiate_closure` revokes every session and access JTI in the same transaction. The 202 therefore carries `closure_token`. |
| 2. Poll | `GET user/account/close/status` | `X-Closure-Token: <closure_token>`, or a session if the host's auth backend lets the (now deactivated) user log back in. |
| 3a. Cancel | `POST user/account/cancel-close` | Same two. Reopens the account, emits `user.deletion_cancelled`. |
| 3b. Grace ends | `process_expired_grace_periods` | The token expires with the grace period; the closure moves to `deleting` and the status endpoint keeps answering until then. |

`closure_token` (`closure_token.py`) is a `django.core.signing` value — an HMAC
over `{closure id, subject, exp}` with the project `SECRET_KEY`
(`SECRET_KEY_FALLBACKS` honoured on read), returned **once** with the 202 and
`null` on every other response. Nothing is persisted; there is no second
credential table. It authenticates nobody: it is accepted by the closure status
and cancel endpoints only, only for the closure it names, and `exp` is that
closure's own `grace_ends_at` — the capability dies exactly when the
cancellable window does.

Refusals: `error.401.gdpr.closure_token_invalid` (not signed by this project),
`error.401.gdpr.closure_token_expired` (grace over — the account is being
erased and cannot come back), `error.403.gdpr.closure_token_scope` (the token
names an earlier closure of the same subject; a user may close, cancel and
close again, and the first round's token must not act on the second). No
credential at all is `error.401.unauthorized`, as before.

It travels in a **header, never a query string** — the same rule the export
download token was moved to, for the same reason: a URL lands in access logs,
browser history, `Referer` and every proxy in between.

**Login during grace is unchanged.** `initiate_closure` still deactivates the
user, and the closure gate still admits `closing` deliberately, so a host whose
auth backend authenticates inactive users (`AllowAllUsersModelBackend`, or its
own) can log the subject back in and cancel from a real session. Django's
default `ModelBackend` refuses an inactive account, so on a stock deployment
the token is the only way back — which is what it is for. This module does not
re-enable login during grace: that is the host's authentication policy, not the
erasure module's.

## Unfinished erasures

A closure enters `deleting` when its grace ends and leaves it only for
`deleted`. `process_expired_grace_periods` (hourly) runs `deleting` closures
whose `erasure_next_attempt_at` is null or past, oldest first, at most
`ERASURE_RETRY_BATCH` per run, from where the last attempt stopped:

| Where it stopped | What the next attempt does | Counts towards the cap |
|---|---|---|
| A local provider, the identity erasure or an event delivery raised | Runs the providers without a local receipt, then the rest of the local work | yes |
| A declared local owner has no registered provider | The same. The identity is not erased until every local owner has a receipt, because providers find their rows by the user's e-mail or phone | yes |
| Awaiting remote receipts inside their deadline | Nothing; looks again after the last deadline | no |
| Remote owners timed out | Asks the silent ones again, same correlation id | yes, in a budget of its own |
| Every owner answered, inventory unsound (`gdpr.E001/E002`) | Tries to certify again | yes |
| Every owner answered, an identity mirror is not declared (`identity_mirror:<service>:NotDeclared`) | Tries to certify again | yes |
| The identity is erased and a local owner has no receipt | Nothing: stuck, `<owner>:RegisteredAfterIdentityErased` | stuck at once |
| The user is active again (`is_active`), also before the first attempt | Nothing: stuck, `UserActiveDuringErasure`; stays in `grace` if the erasure had not begun | stuck at once |
| `cancelled_at` is set (a 0.9.6 worker overwrote a cancelled closure) | Nothing: stuck, `CancelledDuringErasure` | stuck at once |

With `ALLOW_ERASURE_WITHOUT_RECEIPTS` on, an unregistered local owner does not
hold the identity back: the erasure is certified with `completeness_waived`.

Declaring a **new local owner** makes every closure that still waits for remote
receipts stuck (`RegisteredAfterIdentityErased`): correct, but expect it.

`execute_deletion` called directly by a host does not check that the grace
period is over. It never did; only the worker selects by `grace_ends_at`.

A repeated receipt never replaces the first one: an owner that was asked again
finds nothing left and reports zero counts under the same receipt id.

**Budgets** at the defaults. Local work: ten attempts, spaced 15 min doubling
to 24 h, about 3.5 days to the cap. Silent remote owners: the first request and
ten more, each waiting `OWNER_TIMEOUT_HOURS` (24 h) plus up to an hour or two
for the hourly tasks, about 11.5 days to the cap.

### Stuck

After `ERASURE_MAX_ATTEMPTS`, or at once for the three codes above, the closure
is stuck: `erasure_stuck_at` is set, the status stays as it is (`deleting`, or
`grace` for an account restored before its erasure began) and only an operator
runs it again. That is an unmet erasure
obligation, not a closed case. Each transition gives one signal of each kind:

- the action `gdpr.erasure.stuck`, in one transaction with the mark. Without an
  outbox a raising subscriber rolls both back and the next run repeats them;
- after the commit, `stapel_core.observability.report_message("GDPR erasure
  stuck")` for the configured `ERROR_REPORTER`, and one ERROR log line. With
  stapel-alerts installed that log line is what opens the issue (it captures
  WARNING and above); this module does not call `capture` as well, which would
  open a second one. For the same reason do not combine it with core's
  `LoggingErrorReporter`;
- the gauge below, for as long as it lasts.

`erasure_last_error` holds `<provider>:<exception class>`, never a message;
`dispatch(<owners>)` means a subscriber raised while an event was delivered
in-process, and names the owners it can have been.

What to do: read `last_error`, fix the cause, then
`manage.py gdpr_stuck_erasures --redrive <closure id>`. Three codes need more:

- `<owner>:RegisteredAfterIdentityErased` — its provider cannot find the rows
  any more and is never run. Erase them by user id, then record that with
  `gdpr_orchestrator.mark_section_erased(<correlation id>, "<owner>",
  "manual:<ticket>")`; the last receipt completes the erasure.
- `UserActiveDuringErasure` — somebody reopened the account. A closure clears
  `is_active` and only a cancellation sets it again, so that flag is the
  signal; logins are not, because a user in grace may log in to cancel. To
  erase anyway: `--redrive <closure id> --erase-active-user`, which deactivates
  the account and revokes its sessions first. To keep the account: a closure
  listed with `status=grace` can simply be cancelled, by the user or with
  `gdpr_orchestrator.cancel_closure(<user id>)`; nothing was erased. For one in
  `deleting`, place a `LegalHold` and set the closure to `cancelled`; data
  erased by earlier attempts does not come back.
- `CancelledDuringErasure` — the closure was cancelled, then a 0.9.6 worker
  wrote `deleting` over it. Keep the account as above, or erase it with the
  same flag.

**Limit in a split fleet.** `is_active` is read from this service's own copy of
the user row. An account restored only in the auth service is not seen and is
erased. Restore an account by cancelling its closure, not by setting the flag
in auth.

**Run stapel-gdpr in the same Django project as stapel-auth.** Elsewhere, auth's
user row is neither deactivated nor erased, its sessions are not revoked on
closure unless you subscribe to `user.sessions_revoked` or set
`SESSION_REVOKER` (`gdpr.W020`), and the closure can still be reported erased.
See [Where the issuer lives](#where-the-issuer-lives).

A receipt that completes the set finalizes a stuck closure too. An active legal
hold pauses retries without spending attempts.

`gdpr_stuck_erasures` lists stuck closures, with `--pending` everything in
`deleting` too; `user=active` and `cancelled=yes` mark reopened accounts before
the worker meets them.
Exit codes: `0` nothing stuck / re-drive completed or awaiting receipts; `1`
re-drive refused (`unknown_closure`, `not_deleting`, `closure_processing_disabled`,
`legal_hold`, `user_active`, `closure_cancelled`, `erasure_running`, or no way to
revoke sessions);
`2` bad command line; `3` stuck erasures exist / the re-driven attempt failed
again. `gdpr_redrive_timeouts` leaves reopened and held accounts, cancelled
closures and late local owners alone and counts them as `blocked`.

`gdpr.W018` counts accounts already reported erased without a receipt from a
local owner registered now. It is a database check: `migrate` and
`check --database default` run it.

Metrics, through `stapel_core.observability.metrics` (the deployment's
`METRIC_NAMESPACE` prefixes them):

| Metric | Type | Meaning |
|---|---|---|
| `gdpr_closure_erasures{state}` | gauge | Unfinished closures: `pending` or `stuck`. Alert on `stuck > 0` |
| `gdpr_closure_erasure_oldest_age_seconds{state}` | gauge | Time since the oldest one's grace ended |
| `gdpr_closure_erasure_failures_total{provider}` | counter | Failed attempts, by what failed |
| `gdpr_account_closures_issuer_unconfirmed` | gauge | Accounts reported erased in a project not known to hold the issuer's user table |
| `gdpr_account_closure_processing_enabled` | gauge | `0` while the stop switch is on, as the worker that ran last sees it |

### Where the issuer lives

A closure deactivates and erases the user row of the project it runs in. When
the issuer (the service that signs users in) is another project, this remains
there:

- the user row, with its e-mail, phone, name and password hash, still active,
  so the person can still sign in there;
- its sessions, until the erasure request reaches the issuer, unless
  `SESSION_REVOKER` is set or something consumes `user.sessions_revoked`.

stapel-auth as a remote owner deletes its own records (sessions, devices,
passkeys, linked accounts, audit log) and sends a receipt, so the closure can
reach `deleted`; it does not erase the user row.

`lifecycle.issuer_location()` decides which case this project is:

| Case | Recognised by | Check |
|---|---|---|
| Same project as stapel-auth | `stapel_auth` is installed | none |
| Own issuer | Nothing marks the project as a consumer, **and** it settles session revocation itself: `SESSION_REVOKER`, an in-process subscriber of `user.sessions_revoked`, or `ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION` | info `gdpr.I023`, which states the assumption |
| Not confirmed | Everything else, and always with `JWT_CREATE_USERS_FROM_TOKEN` on, the `stapel_auth.projection` app installed, or a JWT public key without the private one | error `gdpr.E021`; with `ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE` the warning `gdpr.W022` |

`SESSION_REVOKER` alone proves nothing, because a split deployment sets it too.
A split that shows none of the consumer marks (shared HS256 secret, users copied
by the host's own code) and sets a revoker is taken for an own issuer; `I023` is
the only sign of it.

An erasure completed in the "not confirmed" case is marked, accepted or not:
`AccountClosureRequest.issuer_unconfirmed` is true (null: completed before this
was recorded), the outcome on the status endpoints is `incomplete`,
`gdpr_stuck_erasures` prints `reported erased, issuer not confirmed: N`, and the
gauge above counts it. Erase the user row at the issuer by other means.

### Inactivity closure

Off by default. With `INACTIVITY_CLOSURE_ENABLED` on, `check_inactive_accounts`
runs daily over the active accounts and

1. sends `gdpr.inactivity_warning` 60 days before the 365th day without activity,
   and a final one 14 days before it. When a day was missed the letter goes on the
   next run, with the real `days_remaining`;
2. closes the account (30 days of grace, then the erasure) when it is past the 365
   days **and** `InactivityWarning.final_sent_at` is 14 to 44 days old. That time
   is written only after `request_notification` returned `True`;
3. sends `gdpr.inactivity_closed`.

Activity is the newest of `last_login`, a cancelled closure and the answer of the
provider, now or on an earlier run (`InactivityWarning.last_activity_at`).

A letter belongs to one period of inactivity: a final one has to be sent at least
351 days after the last activity, a first one 305. Newer activity voids both
letters. So does a deactivation of the account that a run has seen. After 44 days
a final letter no longer counts, whatever kept the account open. Then a new one is
sent and the 14 days start over.

**The provider is required.** `last_login` moves on a sign-in, not when a token is
refreshed, so by itself it says nothing about a person who stays signed in, and
this module does not read another module's sessions. With stapel-auth in the same
project (0.58.0: `last_used_at` moves on every refresh):

```python
from django.db.models import Max
from stapel_auth.models import UserSession

def last_activity(user):
    used = UserSession.objects.filter(user=user).aggregate(at=Max("last_used_at"))["at"]
    return used or user.last_login
```

Return `None` for "I cannot tell", and `user.last_login` for "I looked, there is
nothing later". **It must not go back in time.** The one above does when session
rows are deleted. The library keeps the newest answer it got, but it asks only from
the 305th day after the last sign-in on, once a day: what was used and deleted in
between is lost. If you prune sessions, store the time of the last use elsewhere.

Provider and veto are called once more under the lock on the user row, right before
the closure. Keep them fast. Let an exception out; do not turn it into a date. Include
everything else that shows use, such as API keys, a subscription or connected
applications. In a split fleet the callable asks the auth service.

What cannot be determined keeps the account:

| Case | Outcome counted | Letters |
|---|---|---|
| No provider, `None`, an exception, not an aware datetime, a time in the future | `unmeasured` | no |
| `last_login` is empty | `never_signed_in` | no |
| `INACTIVITY_CLOSURE_VETO` refuses / raises or cannot be imported | `vetoed` / `veto_failed` | no |
| `is_staff`, `is_superuser` or `staff_roles` | `staff` | no |
| Legal hold / a closure is already open | `held` / `closing` | no |
| No e-mail address, as with a guest | `no_address` | no |
| The transport did not accept the letter | `send_failed` | again on the next run |

The task returns these counts and logs them in one INFO line.

`get_gdpr_beat_schedule()` contains the task when the setting is on. Called inside
the settings module it cannot know that: pass `inactivity_closure=True` there.
`gdpr.W027` says so when `CELERY_BEAT_SCHEDULE` lacks the task.

`InactivityWarning` holds a user id and three times. Like the closure, it stays
after the erasure, as the evidence that the person was warned.

### Stopping erasures

**In an incident, KILL the workers (SIGKILL); do not stop them warm.** The
switch does not stop a run in progress, and a warm celery shutdown lets the
current task finish, possibly the whole batch. Set the switch, kill, then start
them again. A closure killed in the middle is resumed after enabling, once its
claim has expired (an hour at most).

`STAPEL_GDPR["ACCOUNT_CLOSURE_PROCESSING_ENABLED"] = False`, or the environment
variable `ACCOUNT_CLOSURE_PROCESSING_ENABLED=false`, stops the erasure of closed
accounts, in an incident or during a rollout. It is read once, when a process
starts, so restart the workers **and the consumers**.

Whose value you are looking at:

- the gauge `gdpr_account_closure_processing_enabled` is the value **inside the
  running worker**. Every run of `process_expired_grace_periods` sets it, also
  one that is switched off, so after a restart it is current from the next
  (hourly) run. The only other writer is `gdpr_stuck_erasures --redrive`, in its
  own process and only when processing is on there. Consumers do not set it;
- `gdpr_stuck_erasures` prints `account closure processing: disabled` as read by
  **the command's own process**. It proves the configuration, not that a worker
  was restarted.

It takes a boolean or one of `1/true/yes/on`, `0/false/no/off` in any case.
Anything else, blank included, counts as **off**, with an ERROR log line and the
boot error `gdpr.E019`: a typo must not erase anybody.

While it is off:

- the worker, `execute_deletion` and the re-drives do nothing: no claim, no
  provider, no identity erasure, no event, no re-ask;
- a receipt that arrives is stored, but does not complete the account's
  erasure. The first run after enabling does;
- closures can be opened and cancelled, also after their grace period ended;
- deadlines keep running: `sweep_deletion_deadlines` still marks silent owners
  and emits `gdpr.erasure.timeout`.

An account that `request_erasure()`, `gdpr.erasure.open` or
`gdpr_requeue_after_restore` is asked to erase is deactivated at once, and its
request waits in `queued`: no owner is asked before processing is on again.

It does not recall a `gdpr.erasure.requested` that is already out, and it does
not cover erasures without a closure: other subjects, and accounts whose user row
is already erased. Theirs are still announced.
Releases before 0.10.0 do not know the switch.

### Concurrency

A run claims the closure with one conditional UPDATE (`erasure_claim`, matched
against the state it read). In-process **providers** run outside any
transaction, with no row locked. Not everything does: the identity erasure
holds the request and closure rows, and without an outbox comm subscribers run
inside the transaction that emits `gdpr.erasure.requested`, `user.deleted` or
`gdpr.erasure.stuck`. The claim lasts an hour and is renewed before every
provider call; a single provider call longer than that can overlap with a
second run. A run that finds its claim gone, or the closure's correlation id
changed, stops.

A `deleting` closure without any attempt data whose request is younger than an
hour is left alone: a 0.9.6 worker may be running it.

**Lock order** inside one transaction: `ErasureRequest` → `ErasurePart` →
`AccountClosureRequest` → the user row. `mark_section_erased`,
`_maybe_finalize`, the re-drive and the `local_erasure_done` flip all take the
request row first.

## Cancellation

`cancel_closure()` reactivates the local user (`is_active=True`), flips the closure row to `cancelled` and emits `user.deletion_cancelled` — mutation and emit in ONE `mutate_and_emit()` unit, so a failing emit rolls the cancellation back rather than leaving a reactivated account nobody downstream was told about. Consumers that took a reversible action on `user.deletion_initiated` (stapel-notifications deactivating contacts, a service hiding content) subscribe to this to lift it. Before 0.6.0 the cancellation emitted nothing and those consumers recovered only on their next sync with the source of truth.

## App-layer override vs upstream contribution — rule of thumb

**App-layer (no fork, do it in the host project):**
- Anything reachable via `STAPEL_GDPR` keys or the flat settings above (data-owner inventory and its subject map, subject types, purge SLA, erasure authorizer, subprocessor windows, DSAR staff recipients, revocation and identity-erasure seams, download TTL/URL template, key, staging/archive roots, providers, collecting services). Every key has a row in `CONFIG.MD`.
- Deciding who may erase an entity → `ERASURE_AUTHORIZER`, not a fork of `ErasureRequestView`.
- Putting your own entity on the deletion clock → add it to `SUBJECT_TYPES`, claim it in `DATA_OWNERS`, call `POST /erasures` after your soft-delete.
- Adding your app's data to export/deletion → `GDPRProvider` + `GDPR_PROVIDERS`, or `user.deleted` subscriber + `gdpr.section.erased`; either way the owner belongs in `DATA_OWNERS`.
- Refusing closed accounts outside this module's endpoints → add `guards.AccountClosureGuardMiddleware` to `MIDDLEWARE`.
- Reacting to closures/deletions → `@on_action` subscribers in your own app.
- Changing API envelopes, permissions, or routes → subclass views (serializer seams), own `urls.py`.
- Re-scheduling workers → compose your own `CELERY_BEAT_SCHEDULE` instead of `get_gdpr_beat_schedule()`.
- Placing/releasing legal holds → `LegalHold` ORM/admin.

**Upstream contribution (change stapel-gdpr itself):**
- New emitted events (e.g. `user.deletion_cancelled`, an actual `user.export_ready` action) or payload/schema changes.
- Making hardcoded policy constants configurable: 30-day grace period (`models.py`), 30-day export cooldown and 24 h export deadline (`orchestrator.py`), 24-month hash retention (`reregistration.py`), 12-month/60-day/14-day inactivity thresholds, the archive-deletion retry backoff (`CLEANUP_BACKOFF_BASE`/`CAP`, `tasks.py`), the erasure retry backoff and claim lifetime (`ERASURE_BACKOFF_BASE`/`CAP`, `ERASURE_CLAIM_TTL`, `UNCLAIMED_RUN_GUARD`, `orchestrator.py`), the DSAR acknowledgement/resolution windows (`DsarRequest.ACK_BUSINESS_DAYS` / `RESOLVE_DAYS`) and the one-day slack `gdpr_requeue_after_restore` applies to a backup timestamp.
- New orchestrator states, model fields, or migrations; new settings keys; new `import_strings` seams; Django signals.
- If the customization requires monkey-patching, editing this package's code, or touching its models' state machine — it is upstream, not app-layer.
