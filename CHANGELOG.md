# Changelog

## [0.10.3] — 2026-12-24

patch, with **a migration and a changed default**: accounts are no longer closed
because nobody used them, unless the host asks for it.

### Upgrade

1. **The inactivity task no longer runs unless you enable it.** Every release so
   far scheduled it in `get_gdpr_beat_schedule()`: once a day it closed active
   accounts whose `last_login` was 365 days old. Now `gdpr-inactivity-checker` is
   not in the schedule, and the task, started by its name, does nothing while
   `STAPEL_GDPR["INACTIVITY_CLOSURE_ENABLED"]` is off, the default. A scheduler
   that keeps its entries in the database goes on starting it; that is harmless.
2. **First gain time for the accounts already in grace.** This release does not
   cancel their closures, and the closure worker runs every hour: an account whose
   grace has ended can be erased before you reach step 4. Before you migrate or
   restart anything, set `ACCOUNT_CLOSURE_PROCESSING_ENABLED` to `False` (a setting
   or an environment variable) and restart the workers and the consumers on the
   release you run (0.10.0 or later has the switch; on an earlier one disable the
   beat entry `gdpr-account-closure-worker`). It stops the start, the retry and the
   completion of **every** account erasure, those that people asked for included.
   It does not stop a run in progress, new closures, cancellations, or the erasure of
   other subjects. The daily inactivity task of the old release goes on closing
   accounts until step 3. Set it back to `True` when step 5 is done: statutory
   deadlines keep running.
3. One migration, `0011_inactivity_warning`: a new table, no backfill. Run
   `migrate` before any process starts on the new code. The previous release runs
   with the table in place. Then restart beat **and** the workers: a worker on the
   old code still closes accounts.
4. **Look at the accounts the task has already closed.** It closed people it had
   sent no warning, people who kept a session alive without signing in again,
   staff and superusers.

   ```sql
   SELECT CASE status WHEN 'grace' THEN 'in grace'
                      WHEN 'deleting' THEN 'erasure begun'
                      WHEN 'deleted' THEN 'erased' END AS state,
          user_id, initiated_at, grace_ends_at, deleted_at
   FROM gdpr_accountclosurerequest
   WHERE trigger = 'inactivity' AND status <> 'cancelled'
   ORDER BY grace_ends_at;
   ```

   The same in `manage.py shell`:

   ```python
   from stapel_gdpr.models import AccountClosureRequest as Closure

   closed = Closure.objects.filter(trigger=Closure.TRIGGER_INACTIVITY)
   in_grace = closed.filter(status=Closure.STATUS_GRACE)
   erased = closed.filter(status__in=[Closure.STATUS_DELETING, Closure.STATUS_DELETED])
   ```

   Closures that the host opened itself with this trigger or origin are listed too.
5. **Those in grace are still erased when it ends.** To bring an account back:

   ```python
   from stapel_gdpr.orchestrator import gdpr_orchestrator

   gdpr_orchestrator.cancel_closure(user_id)
   ```

   It sets `is_active` again and emits `user.deletion_cancelled`. The sessions stay
   revoked: the person signs in again. It works until the worker takes the closure,
   also after the end of the grace period. Do it **after** the upgrade: the old
   task closes the account again on its next run. The person cannot do
   it alone where a deactivated account cannot sign in: the letters carried no link.
6. An account whose erasure has begun or ended cannot be brought back.
7. To have accounts closed by inactivity, set these, and read "Inactivity
   closure" in MODULE.md first:

   ```python
   STAPEL_GDPR = {
       "INACTIVITY_CLOSURE_ENABLED": True,
       "INACTIVITY_ACTIVITY_PROVIDER": "myapp.gdpr.last_activity",
       "INACTIVITY_CLOSURE_VETO": "myapp.gdpr.keep_account",  # optional
   }
   CELERY_BEAT_SCHEDULE = {**get_gdpr_beat_schedule(inactivity_closure=True)}
   ```

   Without the provider nobody is warned or closed. The behaviour of the earlier
   releases, a closure without a warning, is not available.

### Changed

- `get_gdpr_beat_schedule()` contains `gdpr-inactivity-checker` only when the
  setting is on. A setting cannot be read while the settings module is executed;
  for a call there `inactivity_closure=True` schedules the task.
- `check_inactive_accounts` closes an account only when
  - a final warning is on record that the notification transport accepted 14 to 44
    days ago, in this same period of inactivity: at least 351 days after the last
    activity. An older one, one that activity followed, and one sent before the
    account was deactivated and activated again count for nothing: a new letter goes
    out and the 14 days start over. A letter that was refused or raised is not
    recorded and is sent again on the next run. An account that is past the
    threshold on the first run, or whose day was missed, gets its letter and the
    full 14 days;
  - the host's `INACTIVITY_ACTIVITY_PROVIDER` says when the account was last used,
    and that is 365 days ago. No provider, no answer, an exception or anything but
    an aware datetime that is not in the future keeps the account and is counted as
    `unmeasured`. The newest answer is kept (`InactivityWarning.last_activity_at`),
    and an older one does not replace it;
  - it is not staff: `is_staff`, `is_superuser` or a non-empty `staff_roles`;
  - the host's `INACTIVITY_CLOSURE_VETO` does not refuse. An exception in it keeps
    the account and is logged. Provider and veto are asked again under the lock on
    the user row, right before the closure.
- A cancelled closure counts as activity. The account used to be closed again on
  the next run.
- An account that never signed in (`last_login` empty) is still not closed; it is
  now counted, as `never_signed_in`.
- The letters are sent once each, on the first run that finds them due, instead of
  on every run within 12 hours of the day. `days_remaining` is the real number of
  days. Accounts under a legal hold, vetoed or without an e-mail address get none.
- The task returns and logs the number of accounts per outcome.

Closures opened by the user, by staff or by the host are not affected.

### Added

- `INACTIVITY_CLOSURE_ENABLED`, `INACTIVITY_ACTIVITY_PROVIDER`,
  `INACTIVITY_CLOSURE_VETO`, and the model `InactivityWarning`.
- `gdpr.W027`: closure by inactivity is enabled, with the threshold. `gdpr.W028`:
  it is enabled without an activity provider. `gdpr.E029`: the switch is not a
  boolean, or the provider or the veto cannot be used.

### Known limits

- "Accepted" is what `request_notification` reports: the request is on the bus.
  Whether the letter was rendered, delivered or read is not known here.
- Only an e-mail address is written to. An account without one, a guest for
  example, is never warned and therefore never closed.
- An account is as well measured as the provider: what it does not look at, such as
  API keys or OAuth connections, does not count as activity.
- A provider must not go back in time. One that reads session rows does when they
  are deleted. What it answered to a run is kept, but activity that no run was told
  of is lost with its rows: used and deleted between two runs, while the provider
  failed or the account was deactivated, or before `last_login` was 305 days old
  (accounts are looked at only from then on). The same goes for a time that is
  overwritten with an earlier one after a clock was set back.
- A deactivation that begins and ends between two runs is not noticed. The letter
  then still counts, for at most 44 days.
- Where the closure itself fails on every run, or a veto comes and goes, a new final
  letter goes out each time the last one is more than 44 days old. The failure is
  logged and counted as `failed`.
- The letters still carry no link to cancel, and a sign-in does not cancel.

## [0.10.2] — 2026-12-24

patch, with **a migration, a new argument (`close_active_account`) and new refusals**:
an account erasure is not reported `deleted` while the user row still holds an
e-mail, phone or user name.

**Up to 0.10.1 some of these reports are false.** Only an account closure erased
the user row. An erasure of an `account` opened any other way removed what the
data owners hold, left the row as it was and reported `deleted`, outcome
`complete`:

- `POST /erasures` with `subject_type=account`;
- `request_erasure("account", ...)`, in-process, as the Function
  `gdpr.erasure.request` and as the Action `gdpr.erasure.open`. That includes the
  re-drive that "Upgrade" of 0.10.1 describes, when the row was not erased before;
- `gdpr_requeue_after_restore`: the restored user row kept its e-mail and could
  log in.

One migration, `0010_closure_identity_placeholder`: a nullable column on
`AccountClosureRequest`, no backfill. No new setting. **These calls behave
differently**, for an account whose user row still names a person:

| Call | Before | Now, account active | Now, account inactive |
|---|---|---|---|
| `request_erasure("account", id)`, the Function, the Action | Owners asked; row, login and sessions untouched | **Refused: `account_active`**, unless `close_active_account=True` | **Closed at once, without a grace period and without a way back** |
| `request_erasure(..., source_request=source)` | the same | the same | the same |
| `gdpr_requeue_after_restore` | the same; exit code 0 | Listed; closed again only with `--yes` | Closed again |
| `POST /erasures` | 202 | **400 `error.400.gdpr.unknown_subject_type`** | the same 400 |

With `close_active_account=True` an active account is closed like an inactive one.
A user closes their own account with `POST /user/account/close`, staff uses a DSAR
or `initiate_closure`.

For an account whose row is already erased, or that has no row here, the calls ask
the data owners again as before. The same goes for a **guest**: a row with
`is_anonymous`, the user name it was created with and every other field of
stapel-core's `IDENTITY_FIELDS` empty names nobody. Its owners are asked, the
account stays active, and it can read the report while its access token is valid.
stapel-auth, as a data owner, deletes the guest's sessions, as with 0.10.1: the
current access token works until it expires, and a refresh answers 401. A guest row with an e-mail, a phone, a
chosen name, or for example a first name, a bio or an avatar is an account.

### Fixed

- The erasures above go through the closure: the user is deactivated, the sessions
  are revoked, `user.deletion_initiated` and `user.deleted` are emitted, the
  re-registration hashes are kept, the identity is erased last, and a failure is
  retried by the worker and becomes stuck like any closure. The returned `state`
  is what was reached by then: `deleted`, `erasing`, or `queued` while
  `ACCOUNT_CLOSURE_PROCESSING_ENABLED` is off.
- The user row is read again at the moment an account erasure completes, whatever
  erased it, a host's own `PRIMARY_IDENTITY_ERASURE` callable included. A closure
  whose row was written back while owners were awaited erases it again; if the
  account is active again it stops for an operator. An erasure without a closure
  stays open while the row names a person, also with
  `ALLOW_ERASURE_WITHOUT_RECEIPTS`.
- What an erasure leaves in the e-mail, phone and user name is recorded on the
  closure as keyed hashes. A row that holds anything else later is not erased,
  also when it is an older address of the same person.
- The result of a host's callable is checked across the e-mail, phone and user name:
  an earlier value moved from one of them into another has not been erased. Text is
  compared without regard to case and outer spaces. A phone is compared by its
  digits, with or without a leading `+`, and by what the user model's
  `normalize_phone` makes of it, so spaces, dashes, `(0)`, an extension, `tel:` or a
  missing `+` make no difference. The national form (`020 7946 1005`, `2079461005`)
  and the `00` form of `+442079461005` are **not** recognised as the same number.
- An erasure that the user row holds open has the outcome `incomplete`, and
  `identity_problem` names the fields.
- An account under a legal hold is refused by these calls: `ValueError`
  (`legal_hold`), on the endpoint 409 `error.409.gdpr.legal_hold`. They used to
  ignore the hold. The calls also raise `closure_already_pending` when an open
  closure is going to erase the account. The Action `gdpr.erasure.open` logs these
  refusals and `account_active` and drops the message, as it does for an unknown
  subject type.
- `initiate_closure` and `request_erasure` lock the user row, so that together they
  open one closure. A closure is refused (`closure_already_pending`) on an account
  that is already erased, and `cancel_closure` no longer reactivates one
  (`no_active_closure`).
- `gdpr_requeue_after_restore` exits 1 as long as any account erased since the
  backup is on file, on every run. It opens an account again whose row came back
  after an earlier run.

### Added

- `close_active_account` on `request_erasure` (`gdpr_orchestrator` and `client`),
  the Function `gdpr.erasure.request` and the Action `gdpr.erasure.open`.
- `gdpr_requeue_after_restore --yes` and `--confirm-no-later-erasures`; exit code
  `2` for a refusal that wrote nothing.
- `manage.py gdpr_audit_account_identity`: read-only list of the account erasures
  whose user row still names a person.
- `identity_problem` in the erasure status responses and the admin.
- `active` and `last_login` in the lines of `gdpr_audit_mirror_receipts`.

### Upgrade

1. **Look for host code that erases an `account`** without its own closure:
   - `gdpr_orchestrator.request_erasure("account", ...)`, with or without
     `source_request`, and `stapel_gdpr.client.request_erasure("account", ...)`;
   - `call("gdpr.erasure.request", ...)` and `emit("gdpr.erasure.open", ...)`;
   - `POST /erasures` with `subject_type=account`: use the closure endpoint;
   - `gdpr_requeue_after_restore` in a restore script: it can now refuse, and exits
     non-zero, see step 6.

   For an **active** account the first two now fail with `account_active`; the
   Action only logs it, so an emitter does not notice. Where the person may change
   their mind, use `initiate_closure`. Where the account has to go at once, pass
   `close_active_account=True`; send it over comm only to a gdpr service on this
   release, an earlier one refuses the key. An inactive account is closed for good
   without the argument.
2. **Run `migrate` before any process starts on the new code**: without the column
   it fails with `ProgrammingError`. 0.10.1 runs with the column in place. Then
   deploy every gdpr process, workers and consumers included. An older process can
   still report `deleted` over a row it left alone.
3. **Find the false reports**:

   ```
   manage.py gdpr_audit_account_identity
   ```

   Exit code `0`: nothing is listed; `3`: at least one is. Accounts that "cannot be
   judged" are only counted, also with exit code `0`, see "Known limits". `--json` and
   `--ids-only` are for scripts; `--limit` (1000) bounds the list, not the counts.
4. **Look at each account before you decide.** `active=yes` with a `last_login`
   after the completion means that somebody uses it. An old or empty `last_login`
   does **not** mean that nobody does: it is stamped on sign-in, not when a token
   is refreshed, so a session can be in use for months without it.
5. Re-drive those that have to go, in `manage.py shell`. This replaces the snippet
   of 0.10.1, which now refuses an active account. Take the ids from a **fresh**
   audit (`--ids-only`) before every run, also when you run it first without the
   flag and then with it: a request can be re-driven once, and what is still on
   file afterwards is listed under a new id.

   ```python
   from django.db import IntegrityError

   from stapel_gdpr.models import ErasureRequest
   from stapel_gdpr.orchestrator import gdpr_orchestrator

   for source in ErasureRequest.objects.filter(pk__in=[...]):  # looked at, step 4
       try:
           gdpr_orchestrator.request_erasure(
               source.subject_type, source.subject_key,
               workspace_id=source.workspace_id, requested_by=source.requested_by,
               origin="admin", source_request=source,
               close_active_account=True,  # leave out to skip the active ones
           )
       except ValueError as reason:  # account_active, legal_hold, closure_already_pending
           print(source.pk, reason)
       except IntegrityError:
           print(source.pk, "was re-driven before: run the audit again")
   ```

   It erases the identity too, and cannot be undone. Run the audit again: it lists
   what is left.
6. **A restore since the last closures?** Run the audit; it finds the user rows that
   came back. For the next restore, read "After a backup restore" in MODULE.md.

An erasure that was open without a closure during the upgrade is listed as well:
it does not complete until its account is re-driven.

**Rolling back**: 0.10.1 runs with the new column in place. It reports falsely
again: run the audit after returning.

### Known limits

- Only the user table of this service is read. Where the issuer's table is in
  another project, a report says nothing about it (`gdpr.E021`).
- `gdpr_requeue_after_restore` finds the erasures that are on record here. When this
  service's own tables came from the same backup, those completed after it are
  gone, and only a list of erased ids kept outside the database can replace them.
  The command refuses when no erasure is on record after the backup; it cannot see
  the loss once an erasure has completed after the restore.
- Reports already written are not changed, and their `outcome` stays `complete`
  until the account is re-driven. The audit is what tells.
- **A host that configures its own `PRIMARY_IDENTITY_ERASURE` callable has to make it
  write values that contain nothing of the original**, for example ones derived from
  the primary key. The check compares whole values. A placeholder derived from the
  original is accepted as erased, the report says `deleted`, and the audit does not
  list it: `<email>.deleted`, `deleted-<username>`, a plus-tag, the local part of the
  e-mail kept, the phone inside another string, or the phone in national or `00`
  form. The library's own `anonymize` writes random values.
- **Only the e-mail, phone and user name are measured.** `first_name`, `last_name`,
  `bio` and the other identity fields are not: a callable that leaves them, or moves
  an e-mail or a phone into them, is not detected. `anonymize` clears them.
- Accounts such a callable erased before this release have no record of what it
  left. The audit counts them as "cannot be judged" when they are inactive and
  hold no e-mail or phone that was remembered for re-registration before an
  erasure. **They do not change the exit code: it is `0` when there is nothing
  else**, so read the "cannot be judged" line too. Hashes stored after the identity of their account was erased are of the
  placeholder and do not count; stapel-auth stores such. A re-drive runs the
  callable again, over a tombstone, and records the result. An inactive account
  without a recorded time of the erasure (`identity_erased_at`) is listed as a
  false report; when the callable writes the same values every time, its re-drive
  stays `erasing`, outcome `incomplete`.
- **A guest that was erased and signed up later on the same row** is listed by the
  audit as a false report: nothing on record tells the two apart.
  `gdpr_requeue_after_restore --yes` **would close that live account** when the
  erasure is in its window. Look at the list before you pass `--yes` or
  `close_active_account=True`.
- Superusers get no extra protection from either flag.
- The recorded hashes depend on `REREG_SALT`, or `SECRET_KEY` without it. After a
  change the accounts that a host's callable erased are listed again.

## [0.10.1] — 2026-12-24

patch: an account erasure is complete only when every service that keeps a copy
of the user row has confirmed. For a patch it carries a lot:

- **a migration**, `0009_mirror_receipts`: two new tables, two new columns and a
  wider one on `DataOwnerHealth`; no backfill, reversible;
- **a new setting**, `IDENTITY_MIRRORS`;
- **a behaviour change: a host that lists `identity_mirror` or
  `identity_mirror:users` in `DATA_OWNERS` and has no `IDENTITY_MIRRORS`
  completes no account erasure until it corrects its inventory.** Neither does
  one that omits a service known to mirror users.

Read "Upgrade" first.

### Fixed — an erasure could be reported complete while a copy of the user row remained

Services that consume another service's users keep a copy of each user row, with
its e-mail and phone. stapel-core registers it as the data owner
`identity_mirror:<service>`.

- **Several services under one owner name.** The part was done on the first
  receipt, whichever service sent it; a service whose handler had failed was not
  waited for. Receipts are now counted per service. A shared part is done when
  each service in the new setting `IDENTITY_MIRRORS` has answered, and stays open
  while that list is empty. A receipt whose sender cannot be told closes nothing.
- **A mirroring service that is not a declared owner.** Nothing waited for it and
  the erasure was reported complete. A service that is known to mirror (listed in
  `IDENTITY_MIRRORS`, registered in this process, answering the owner probe, or
  sending a receipt) and is not declared now holds the erasure open. The hold is
  stored on the request (`MirrorHold`). A receipt from such a service after
  completion makes the `outcome` `incomplete`.
- A mirror declared while an erasure is open gets a part in it and is asked.
- An account erasure without a closure, held back by the inventory after its last
  receipt, is certified by the hourly deadline sweep once the inventory is right,
  also when it has timed out.
- A mirror's alive answer was refused by the database when its owner name was
  longer than 50 characters.

Nothing changes for a deployment that declares every mirror under its own name.

### Added

- `STAPEL_GDPR["IDENTITY_MIRRORS"]`, default `[]`.
- Checks: `gdpr.W024` (a mirror owner name that several services share),
  `gdpr.E025` (a service in `IDENTITY_MIRRORS` without a data owner) and
  `gdpr.W026` (an undeclared service answers as a mirror; database check).
- `manage.py gdpr_audit_mirror_receipts`: read-only list of completed account
  erasures without a receipt from every known mirror.
- `mirror_problems` in the erasure status responses and the admin: which services
  are missing. Models `MirrorReceipt` and `MirrorHold`.
- `mark_section_erased(sender=...)` and `record_owner_alive(sender=...)`.

### What releases a hold

- **A service with a name**: it is a declared owner and its receipt for this
  request is here. Another `DATA_OWNERS_VERSION` does not release it.
- **A sender without a name** (a shared name and no service in the event): no
  receipt can be matched to it, so the hold ends when `DATA_OWNERS_VERSION`
  differs from the version it was taken under. The request is then judged by the
  present inventory: a newly declared mirror gets a part and is asked, and with
  every declared and listed mirror confirmed it completes. A sender that still
  has no name holds it again. So change the version **together with** the
  corrected inventory, never before it: the change alone ends this hold, and the
  erasure completes without the service.
- **Either**: the existing waiver `ALLOW_ERASURE_WITHOUT_RECEIPTS`, which
  completes it as `incomplete`.

A re-drive, a timeout or the passing of time alone never does. The request is
judged when a receipt arrives, when the worker retries the closure, on a re-drive, and, when
it has no closure and no open part, by the hourly sweep.

### Upgrade

Rehearsed in scratch on three inventory shapes (own names, a shared name, an
undeclared mirror), not on a live deployment.

1. **Find the services that mirror users**: every service with
   `JWT_CREATE_USERS_FROM_TOKEN` on. Each needs stapel-core 0.81.0 or newer and
   its own `STAPEL_SERVICE_NAME` (or `SERVICE_NAME`). What answered the probe so
   far, from the gdpr database:

   ```sql
   SELECT owner, last_alive_at FROM gdpr_dataownerhealth
    WHERE owner LIKE 'identity\_mirror%' ORDER BY last_alive_at DESC NULLS LAST;
   ```

   A name there with a `last_alive_at` of the last 48 hours that `DATA_OWNERS`
   does not list will hold every account erasure after the upgrade.
2. **Prepare the inventory**: one owner `identity_mirror:<service>` per service
   instead of a shared name, all of them in `IDENTITY_MIRRORS`, and a new
   `DATA_OWNERS_VERSION`. An owner name has at most 50 characters. If the
   services cannot be named yet, keep the shared name and list them in
   `IDENTITY_MIRRORS`; then each must at least set `SERVICE_NAME`. A mirror in
   `DATA_OWNERS_OPT_OUT` has to be declared too: the opt-out no longer lets an
   erasure complete without it.
3. **Set `ACCOUNT_CLOSURE_PROCESSING_ENABLED=false`** on the 0.10.0 processes and
   restart them, if account erasures are open (`gdpr_stuck_erasures --pending`). A
   0.10.0 process still closes a shared part on the first receipt.
4. **Run `migrate` in a quiet moment, before any process of this release
   starts.** It rewrites nothing, but it locks `gdpr_erasurerequest` for its
   foreign keys: it waits behind every open transaction that uses the table, and
   the writes that come after it wait with it. This release reads the new tables
   on every account erasure; 0.10.0 works with them present. `gdpr.W024` does not
   stop `check` or `migrate`. `gdpr.E025` does, and can only follow from
   `IDENTITY_MIRRORS`: declare the owners it names.
5. **Deploy, gdpr consumers included**, with the new inventory in every gdpr
   process at the same time: two versions side by side judge the same request by
   turns.
6. **When no 0.10.0 process is left**, remove the switch.
7. **After the next daily owner probe** run `manage.py check --database default`.
   `gdpr.W026` names the mirrors that are still not declared. Declare them and
   change `DATA_OWNERS_VERSION` again. Before that probe `gdpr.W006` lists the
   newly declared names as silent; it goes away with their first answer.
8. **Look at the open erasures**: `mirror_problems` in the status response or the
   admin names what each one waits for. After the correction:
   - a closure goes on with the worker's next attempt (at most 24 hours later); a
     stuck one needs `gdpr_stuck_erasures --redrive <closure id>`;
   - a request without a closure goes on with the hourly sweep. If it has timed
     out with owners that never answered, it needs `gdpr_redrive_timeouts`.

   A re-drive asks again; it does not release a hold.

   **A named service that is gone for good** never answers, and removing it from
   the settings does not release the erasures it holds. The waiver is the only
   way out: with `ALLOW_ERASURE_WITHOUT_RECEIPTS` on, a held erasure completes
   when it is judged next, a timed-out one after `gdpr_redrive_timeouts`, and
   both report `incomplete`. The setting applies to every erasure that is judged
   while it is on, not only to these: switch it off again right after.
9. **Review the erasures already completed**; they are not changed, and their
   `outcome` stays as it was. With the inventory corrected:

   ```
   manage.py gdpr_audit_mirror_receipts
   ```

   Exit codes: `0` nothing is listed; `3` the main list has entries; `4` only the
   section with an unknown arrival has.

   The main list has the erasures that completed while the missing service was
   known here, and those closed under a shared name. A second section has those
   for which nothing says whether the service kept copies at the time: **a mirror that 0.10.0 did not wait for is
   normally there, so read it.** Erasures that completed before the service first
   answered here are only counted. A service that joined the fleet later cannot
   hold those accounts, but one that ran for a while without answering the probe
   can: then list them with `--include-before-arrival`.
10. **Drive the listed ones again** by a new request for the same account, in
    `manage.py shell`:

    ```python
    from stapel_gdpr.models import ErasureRequest, LegalHold
    from stapel_gdpr.orchestrator import gdpr_orchestrator

    for source in ErasureRequest.objects.filter(pk__in=[...]):  # --ids-only
        if LegalHold.is_held(source.subject_key):
            continue
        gdpr_orchestrator.request_erasure(
            source.subject_type, source.subject_key,
            workspace_id=source.workspace_id, requested_by=source.requested_by,
            origin="admin", source_request=source,
        )
    ```

    It asks every account owner again; they are idempotent. A second request for
    the same source raises `IntegrityError`. Silent owners:
    `gdpr_redrive_timeouts`. Once the new request completes, the audit no longer
    lists the account.
11. **Rolling back** to 0.10.0 needs no schema change. 0.10.0 then completes
    erasures by its own rule again: run the audit after returning. Reversing
    `0009` deletes the per-service receipts, the holds, and the probe answers of
    owners whose name is longer than 50 characters. While the tables exist,
    0.10.0 cannot delete an `ErasureRequest` row that has such rows; this library
    never deletes them.

**Erasures open during the upgrade** keep their receipts. A shared part that
0.10.0 had closed is opened again, and its services are asked again after its
deadline (`OWNER_TIMEOUT_HOURS`); they answer with zero counts if the copy is
gone. Until the inventory is right the request stays `erasing` or `timeout`. Its
closure shows `identity_mirror:Timeout` or `identity_mirror:<service>:NotDeclared`
in `erasure_last_error` and becomes stuck after `ERASURE_MAX_ATTEMPTS`.

**Moving from a shared name to own names.** The last probe answer under the
shared name stays valid for `OWNER_ALIVE_MAX_AGE_HOURS` (48) and does not say who
sent it. It stops counting at once when `DATA_OWNERS_VERSION` has changed **and**
`IDENTITY_MIRRORS` is not empty **and** every service in it is a declared owner.
So set all three together, after every service got its name. Without the list, new
account erasures are held until that answer is 48 hours old, and those already
held stay held until the version changes again. A service that still has no name
answers the next probe under the shared name and holds erasures again.

### Known limits

- A service that keeps copies, is not declared or listed, and neither answers the
  probe nor sends a receipt cannot be known here: this service does not see other
  services' settings or tables. That includes stapel-core before 0.79.0, which has
  no mirror eraser. `IDENTITY_MIRRORS` is as complete as the host makes it.
- An alive answer older than `OWNER_ALIVE_MAX_AGE_HOURS` holds no new erasure: a
  mirror that was switched off with its database kept is forgotten after that.
- Between a new `DATA_OWNERS_VERSION` with a complete `IDENTITY_MIRRORS` and the
  next owner probe, a service that still has no name and is not listed holds no
  erasure. Its receipt, if one comes, does.
- Behind a shared name that is a declared owner, the services in
  `IDENTITY_MIRRORS` are what an erasure waits for. Removing one from the list
  while it has not answered ends that wait, unless it answered the probe
  recently.
- `DATA_OWNERS_VERSION` is the only sign of a corrected inventory. Changed
  settings under the same version do not end the hold of an unnamed service.
- Two services with the same `STAPEL_SERVICE_NAME` cannot be told apart. The
  shared fallback name is recognised by the app label of *this* project's user
  model; a service with another user model falls back to another name.
- A receipt is the service's own statement. stapel-core skips a copy it takes for
  erased already (`is_tombstoned`), which it decides by the user name or the
  e-mail alone: a copy onto which one of the two was written back is confirmed
  without being erased, also when it is driven again.
- The bus is trusted, as in 0.10.0: neither the owner name nor the sender in a
  receipt is authenticated.
- The hourly sweep looks at every held request without a closure, so its work
  grows with their number.

## [0.10.0] — 2026-12-23

minor: account erasures are retried until they complete or need an operator.
**Read "Upgrade" before deploying: do not let 0.9.6 and this release erase at
the same time, and expect the first run to resume every unfinished erasure.**
A deployment where stapel-gdpr runs in another project than the issuer does
not pass `manage.py check` until it accepts what that means (`gdpr.E021`).
One additive, reversible migration (`0008_closure_erasure_retry`: six columns
on `AccountClosureRequest`, no backfill, database defaults on the NOT NULL
ones). No new schedule entry.

### Upgrade

These steps were not rehearsed on a live deployment; a rehearsal on a stand
follows the release.

An erasure cannot be undone, and 0.9.6 processes do not know the claims this
release relies on. Run together, an old worker can overwrite a closure the new
one is erasing (every provider runs twice, `user.deleted` goes out twice), and
an old web process can cancel a closure the new worker is erasing: the user
gets the account back with part of the data gone. So nobody erases during the
rollout. A rolling deploy with processing on is **not** safe for this release.

1. **Stop erasures on 0.9.6.** Remove `gdpr-account-closure-worker`
   (`stapel_gdpr.tasks.process_expired_grace_periods`) from the schedule, beat
   or cron, and keep it removed until step 6: an old worker executes that task
   whoever queued it, also when the new beat did. Do not run
   `gdpr_redrive_timeouts` either, nor any host code that calls
   `execute_deletion`. Then wait for a run in progress: `celery
   inspect active`, `reserved` and `scheduled` no longer name the task on any
   worker and the broker queue holds none; with cron, its process has exited.
2. **Size what will be resumed** (read-only):

   ```sql
   -- every closure the first runs will resume
   SELECT count(*) FROM gdpr_accountclosurerequest
    WHERE status = 'deleting' AND grace_ends_at < now();
   -- of those, closures whose silent owners will be asked again
   SELECT count(DISTINCT c.id) FROM gdpr_accountclosurerequest c
     JOIN gdpr_erasurerequest e ON e.closure_id = c.id
    WHERE c.status = 'deleting' AND e.state = 'timeout';
   -- closures that were cancelled and set back to deleting by a 0.9.6 worker
   SELECT id FROM gdpr_accountclosurerequest
    WHERE status = 'deleting' AND cancelled_at IS NOT NULL;
   ```

   Each of the second group sends `gdpr.erasure.requested` again, under the
   same correlation id, to every subscriber. The worker does not repeat
   `user.deleted`; only `gdpr_redrive_timeouts` does. The third group is not
   erased: it becomes stuck with `CancelledDuringErasure` and waits for a
   decision.
   One hourly run takes at most `ERASURE_RETRY_BATCH` (100) of these closures,
   oldest first; closures whose grace period ended meanwhile come on top.
3. **Deploy with `ACCOUNT_CLOSURE_PROCESSING_ENABLED=false`** in every process
   of this release, and run `migrate`. Upgrade the gdpr consumers first. A
   rolling deploy is fine here.
   Run `manage.py check` on the new image **before** that: `gdpr.E021` stops
   `check` and `migrate`, and every other `manage.py` command, bus consumers
   included (web servers and celery workers are not stopped by it), where
   stapel-auth is not in this project and nothing shows that the project is its
   own issuer. An own issuer sets
   `SESSION_REVOKER`; a split deployment reads "Known limits" and decides about
   `ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE`.
   `gdpr.W017` is expected; `gdpr.E019` means that the value was not understood
   (it counts as off). `migrate` may also print `gdpr.W018` (below). Then
   `manage.py gdpr_stuck_erasures --pending` must print `account closure
   processing: disabled` and lists every closure in `deleting`. That is the
   value the command itself read; a running worker keeps the one it started
   with, shown by the gauge `gdpr_account_closure_processing_enabled`.
   **Look for `user=active` and `cancelled=yes`**: accounts reopened by hand, by
   support for example, and closures that were cancelled. They are not erased;
   they become stuck and wait for a decision. An account that must not be
   erased and is *not* marked needs a `LegalHold` now; the worker skips held
   accounts.
4. **Split deployments only: ask the auth service.** A deployment where
   stapel-gdpr runs inside the issuer's (auth) service counts as a monolith for
   this step: skip it.

   Run stapel-gdpr in the same Django project as stapel-auth. Elsewhere, auth's
   user row is neither deactivated nor erased, its sessions are not revoked on
   closure unless you subscribe to `user.sessions_revoked` or set
   `SESSION_REVOKER` (new check `gdpr.W020`), and the closure can still be
   reported erased (new check `gdpr.E021`).

   There, `user=active` reads this service's own copy of the row, and an
   account that support restored in auth alone looks closed here **and would be
   erased**. Take the ids from the gdpr database:

   ```sql
   SELECT id AS closure_id, user_id, status, initiated_at, grace_ends_at
     FROM gdpr_accountclosurerequest
    WHERE status = 'deleting' OR (status = 'grace' AND grace_ends_at < now());
   ```

   and look them up in the auth database (`users` is the table of the default
   `users.User`; a custom user model has its own):

   ```sql
   SELECT id, is_active, last_login FROM users
    WHERE is_active AND id IN ('<user_id>', '<user_id>');
   ```

   Every id returned is active at the issuer and needs a decision **before
   step 6**. To keep the account: in `grace`, cancel the closure
   (`gdpr_orchestrator.cancel_closure("<user_id>")` in `manage.py shell`); in
   `deleting`, place a hold (`LegalHold.objects.create(user_id="<user_id>",
   reason="restored by support")`, or the admin).

   *How to read the answer.* stapel-auth does not follow a closure by itself:
   unless your deployment deactivates the account in auth when it is closed,
   `is_active` is true there for **every** closure and proves nothing. Then
   compare with the support records, and look at the rows whose `last_login` is
   later than `initiated_at`; the restore itself leaves no date in this table.
   An old `last_login` does not prove that the account is unused: it is stamped
   only when a session is issued, and a token refresh does not move it.
   If in doubt, place a hold: it can be released, an erasure cannot be undone.

   Repeat this for closures whose grace period ends later, or make support
   restore accounts by cancelling the closure: this release does not ask auth.
5. **Confirm that no 0.9.6 process is left**: workers, beat, consumers, web,
   and shells or cron jobs on the old image. No 0.9.6 consumer may remain: it
   does not know the switch and can certify an erasure during the pause.
6. **Enable**: remove `ACCOUNT_CLOSURE_PROCESSING_ENABLED=false`, restart, put
   the schedule entry back. Check that `gdpr_account_closure_processing_enabled`
   is 1. A closure that an old worker left unfinished less than an hour ago is
   picked up once its request is an hour old.
7. **Alert on stuck erasures.** Stuck is an unmet erasure obligation, not a
   closed case: alert on `gdpr_closure_erasures{state="stuck"} > 0` and
   subscribe to `gdpr.erasure.stuck`. For each one read `last_error`, fix the
   cause and run `manage.py gdpr_stuck_erasures --redrive <closure id>`; exit
   code 3 means it failed again. MODULE.md, "Stuck", covers the codes that need
   more than that. At the defaults a closure whose local work keeps failing is
   stuck after about 3.5 days, one whose remote owners stay silent after about
   11.5 days (`OWNER_TIMEOUT_HOURS` = 24); the two are counted separately.
8. **Adjust existing alerts.** `gdpr.erasure.timeout` can now fire once per
   re-ask cycle: up to 11 times per closure at the defaults, 12 if its local
   work also failed for longer than the owners' deadline, and again after a
   re-drive. De-duplicate on `correlation_id`. The worker's failure lines name
   the closure and the exception class; they no longer carry the user id or the
   exception text.

#### Rolling back

**Rolling this release back is not safe without a `LegalHold` on every closure
you want to keep**: 0.9.6 ignores the stuck mark; its worker resumes reopened
accounts in `grace`, and a cancelled closure left in `deleting` is reached there
by `gdpr_redrive_timeouts` or a direct call. Place the holds, switch
processing off and stop the workers before the first 0.9.6 process starts; the
two releases must not erase at the same time in this direction either.

#### Known limits

- **stapel-gdpr in another project than the issuer.** A closure deactivates and
  erases the user row of the project it runs in. When that is not the issuer's,
  the following remains at the issuer: the user row with its e-mail, phone,
  name and password hash, still active, so the person can still sign in there;
  and, until the erasure request reaches it, its sessions, unless
  `SESSION_REVOKER` is set or something consumes `user.sessions_revoked`.
  stapel-auth as a remote owner answers the erasure request by deleting its own
  records (sessions, devices, passkeys, linked accounts, audit log) and sends a
  receipt; it does not erase the user row. The closure can therefore reach
  `deleted`. From this release such closures are marked `issuer_unconfirmed`.
- A retry runs an owner again, and an owner that replaces the user id by a
  pseudonym in a uniquely constrained column fails on every retry if the
  account wrote new rows after the first attempt (`courses` certificates,
  `referrals`). Such a closure ends up stuck with that owner, or the event
  delivery that reached it, in `last_error`; remove the new rows and re-drive
  it.

### Fixed — an account erasure that failed is retried until it completes

- When an in-process provider, the primary-identity erasure or the delivery of
  `gdpr.erasure.requested` / `user.deleted` raised, the closure stayed in
  `deleting` and nothing ran it again: `process_expired_grace_periods` selected
  `grace` rows only. It now also takes `deleting` closures whose next attempt
  is due, including those whose remote owners timed out.
- Attempts are persisted and bounded: 15 min doubling to 24 h, at most
  `ERASURE_MAX_ATTEMPTS`, counted separately for the local work and for silent
  remote owners. Waiting for a receipt inside its deadline costs nothing. After
  the cap the closure is stuck (`erasure_stuck_at`); its status stays
  `deleting`, so the account remains closed and is never reported erased.
- A retry does not run a provider that already has a local receipt and does not
  erase the identity twice. A provider without a receipt is run again,
  `anonymize()` included.
- One run per closure: runs claim it with a conditional UPDATE, and a dead
  run's claim expires after an hour. In-process providers run with no row
  locked. Comm subscribers do not when there is no outbox: they run inside the
  transaction that emits, which holds the request row and, for `user.deleted`,
  the closure row. The identity erasure and its mark are one transaction.
- The final flip is taken under row locks; two last receipts arriving together
  can no longer both leave the request open. `cancel_closure` locks the row it
  cancels, and `execute_deletion` no longer erases a closure cancelled since it
  was read.

### Fixed — an account could be reported erased while an owner kept its data

- The identity was erased although a declared local owner had no registered
  provider. Providers find their rows by the user's e-mail or phone, so one
  registered later matched nothing and passed for done. An unregistered local
  owner is now a failed attempt (`<owner>:NotRegistered`), and the identity is
  erased only when every declared local owner has a receipt (except under
  `ALLOW_ERASURE_WITHOUT_RECEIPTS`, which records `completeness_waived`).
- Where the identity is already gone, such an owner is neither run nor asked,
  and its `gdpr.section.erased` is refused, unless it only repeats a receipt
  that is already recorded. The closure becomes stuck with
  `<owner>:RegisteredAfterIdentityErased`.
- New check `gdpr.W018` (database): how many accounts were reported erased
  without a receipt from a local owner that is registered now. A count per
  owner; nothing is repaired.
- New check `gdpr.E021`: stapel-auth is not in this project and nothing shows
  that the issuer's user table is. An own issuer passes when no setting marks
  the project as a consumer (`JWT_CREATE_USERS_FROM_TOKEN`, the
  `stapel_auth.projection` app, a JWT public key without the private one) and it
  settles session revocation itself (`SESSION_REVOKER`, an in-process subscriber
  of `user.sessions_revoked`, or `ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION`);
  the info message `gdpr.I023` then says what was assumed. Otherwise
  `ALLOW_CLOSURE_WITHOUT_ISSUER_ERASURE` (default `False`) accepts the limit and
  leaves the warning `gdpr.W022` on every start.
- An account erased in such a project is marked, accepted or not:
  `AccountClosureRequest.issuer_unconfirmed` (null on closures completed by
  earlier releases), outcome `incomplete` instead of `complete` on the status
  endpoints, a line in `gdpr_stuck_erasures`, and the gauge
  `gdpr_account_closures_issuer_unconfirmed`.
- New check `gdpr.W020`: comm runs over a broker, no `SESSION_REVOKER` is set
  and stapel-auth is not in this project, so the revocation of a closed
  account's sessions is announced but not confirmed.

### Changed

- `user.deleted` is emitted once automatically, by the run that finished the
  local work. The worker's new re-ask of silent owners does not repeat it;
  `gdpr_redrive_timeouts` still does, as in 0.9.6. An owner that listens to
  `user.deleted` only is therefore reached again by that command alone;
  subscribe to `gdpr.erasure.requested`.
- An account that is active again (`is_active`) is not erased automatically:
  its closure is stuck with `UserActiveDuringErasure`. A closure clears that
  flag, so a set one means that somebody restored the account. If the erasure
  had not begun the closure stays in `grace` and can still be cancelled. The
  flag is read from this service's own user table (Upgrade, step 4).
- Nor is an account whose closure was cancelled and then overwritten with
  `deleting` by a 0.9.6 worker: stuck with `CancelledDuringErasure`, also when
  the user is inactive for another reason.
- `gdpr_redrive_timeouts` skips such accounts, accounts under a legal hold,
  cancelled closures and local owners that came too late, counts them as
  `blocked`, and clears the stuck mark of what it does re-drive.
- Three more log lines (account completed, no erased identity, re-registration
  hashes not stored) no longer carry the user id or the exception text.

### Added

- `ACCOUNT_CLOSURE_PROCESSING_ENABLED` (default `True`): the stop switch for
  account closures, for rollouts and incidents. Off, no account erasure is
  started, retried or completed and no silent owner is asked again; receipts
  are stored and count after enabling. Shown by `gdpr.W017`, a gauge,
  `gdpr_stuck_erasures` and a log line. It does not cover entity erasures or
  erasures opened directly through `request_erasure`, and it does not stop a
  run in progress: in an incident, kill the workers. A value that is not a
  boolean word, blank included, counts as off, is logged at ERROR and is the
  new boot error `gdpr.E019`.
- `ERASURE_MAX_ATTEMPTS` (default `10`) and `ERASURE_RETRY_BATCH` (default
  `100` unfinished erasures per run, `0` = no limit).
- Action `gdpr.erasure.stuck` `{closure_id, correlation_id, attempts,
  last_error, stuck_at}`, once per transition, without a user id; plus a report
  through core's `ERROR_REPORTER` and an ERROR log line, which is what
  stapel-alerts captures.
- Command `gdpr_stuck_erasures [--pending | --redrive CLOSURE_ID
  [--erase-active-user]]`. Exit codes: 0 nothing stuck / re-drive accepted, 1
  re-drive refused, 2 bad command line, 3 stuck erasures exist / the re-drive
  failed again.
- Metrics, refreshed by every worker run: gauges `gdpr_closure_erasures{state}`
  and `gdpr_closure_erasure_oldest_age_seconds{state}` (`pending`, `stuck`),
  `gdpr_account_closure_processing_enabled`,
  `gdpr_account_closures_issuer_unconfirmed`, counter
  `gdpr_closure_erasure_failures_total{provider}`.

## [0.9.6] — 2026-12-09

Patch. One additive migration (`0007_export_cleanup_pending`: three columns,
no backfill; the NOT NULL ones carry a database default, so pods still on
0.9.5 keep inserting rows during a rolling deploy). Hosts on celery beat pick up the new schedule
entry through `get_gdpr_beat_schedule()`; cron hosts add
`stapel_gdpr.tasks.reconcile_export_store` (daily).

### Fixed — a failed archive deletion no longer orphans the archive

- `expire_export` and the download view nulled `archive_path` and marked the
  request EXPIRED even when the store delete failed. The purge skips EXPIRED
  rows and its consumed-orphan pass needs a key, so a personal-data archive
  stayed in the store with nothing left that knew its key.
- The token is revoked and the status set at once, independent of the
  delete. The key is dropped only when the store confirms the object deleted
  or absent; an error from `exists()` or `delete()` is not read as absence.
  Otherwise the row is `cleanup_pending` with `cleanup_attempts` and
  `cleanup_next_attempt_at`, and `purge_expired_exports` retries it with
  exponential backoff (15 min doubling, capped at 24 h, never abandoned;
  every failure logged at ERROR).
- New `reconcile_export_store` task (beat entry
  `gdpr-export-store-reconcile`, daily 04:30 UTC): flags retired rows that
  still name a key, and deletes a store key only when it has exactly the
  archive-key shape (`exports/<uuid4>/export_<id>[_<suffix>].zip`), belongs
  to an existing retired (expired or downloaded) request, and no row names
  it. Foreign files, malformed keys, keys of live or in-progress requests
  and keys with no request row are never touched. It also removes archives
  earlier releases orphaned this way. A store that cannot be listed is
  logged, never treated as empty.
- `export_store.remove_archive` returns `deleted` / `absent` / `failed`;
  `export_store.list_archive_keys` lists the archive prefix;
  `export_store.parse_archive_key` recognises an archive key.
  `delete_archive` keeps its boolean result.

## [0.9.5] — 2026-12-02

Contract artifacts regenerated under stapel-core 0.100.0; floor raised.

## [0.9.4] — 2026-11-20

Patch. No migration. Requires stapel-core >= 0.99.5.

### Fixed — the closure token is a declared credential

- `GET user/account/close/status` and `POST user/account/cancel-close` accept a
  session OR the `X-Closure-Token` the closure's 202 returned; neither is a
  401. The schema said "session only" (profile 2) or "session or anonymous"
  (profile 1), so a generated client could not know the token authenticates,
  and the anonymous token poll looked like an unauthenticated read. Both now
  declare a `ClosureTokenAuth` apiKey scheme (header `X-Closure-Token`) as an
  alternative to the session, with no anonymous alternative
  (`core.accepts_credentials`). The header parameter stays for clients
  generated before.

## [0.9.3] — 2026-11-20

Patch. No migration.

### Changed — the celery-optional shim is core's

- Jobs are declared with `stapel_core.background.background_task`; the
  package's own `InlineTask`/`_task` copy is gone and `run_data_export` is
  one function with both faces (celery retries 3 x 300 s; inline logs the
  failure and leaves the request to `sweep_pending_exports`).
  `stapel_gdpr.tasks.InlineTask` stays importable (re-exported from core).
  Task names are unchanged. Requires `stapel-core>=0.99.3`.

## [0.9.2] — 2026-11-20

Patch. No migration. Requires stapel-core 0.99.2. A host that runs celery
workers or `get_gdpr_beat_schedule()` installs `stapel-gdpr[celery]` (or keeps
celery in its own requirements, as every worker host already does).

- **Celery is optional.** `tasks.py` imported it at module level and the
  package declared `celery>=5.3` for that import. With celery installed every
  job is a celery task under its previous name (`run_data_export` keeps its
  retry ladder); without it each is an `InlineTask` run in the calling
  process, and a failed inline export is logged and left pending for
  `sweep_pending_exports`. New `celery` extra (in `all`).
  `tests/test_celery_optional.py` imports every job with celery unimportable.
- **Contract profile 2:** `docs/schema.v2.json` beside the unchanged-profile
  `docs/schema.json`; `errors.json` under stapel-core 0.99, the
  committed-shape test accepts `param_types`.
- Gates: `tests/test_contract_profile2.py` on stapel-tools 0.84.0's
  `contract_gates`; CI installs celery and stapel-tools>=0.84.0 for the suite.

## [0.9.1] — 2026-11-04

### Added — `gdpr_redrive_timeouts`: timed-out erasures can be finished

An erasure whose owners were silent past their deadline was parked in TIMEOUT
for good: `_maybe_finalize` acted only on QUEUED/ERASING, and
`gdpr_requeue_after_restore` only picks up DELETED requests. For an account
closure that meant `deleting` forever, with the primary identity already
erased. `manage.py gdpr_redrive_timeouts` resets the unanswered parts with a
fresh deadline, re-emits `gdpr.erasure.requested` (and the legacy
`user.deleted` for an account) under the same correlation id, and finalizes
the request as soon as the receipts are complete. Idempotent; `--dry-run`
prints counts only; `--subject-type` and `--limit` narrow a run.

### Fixed — a late receipt that completes a TIMEOUT request finalizes it

A receipt that arrives after the deadline sweep marks its part done; when it
is the last one the request now flips to DELETED. A partial late receipt
never finalizes and never takes the `ALLOW_ERASURE_WITHOUT_RECEIPTS` waiver.

## [0.9.0] — 2026-10-22

### Fixed — an acknowledgement that was not queued is not recorded as sent

`request_notification()` reports a failed publish by returning False, not by
raising, and the DSAR intake stamped `ack_sent_at` and ACKNOWLEDGED either
way. It now records the acknowledgement only when the request was queued, so
`gdpr.W008` and `sweep_dsar_deadlines` see the open clock. Both DSAR letters
also carry `resolve_due_date` (the answer-by date as YYYY-MM-DD), which the
stapel-notifications 0.28.0 copy reads.

### Added — `gdpr.W015`: the closure guard is not wired

`AccountClosureGuardMiddleware` is host-wired and nothing said when it was
missing: an account in its closure grace period, or being erased, kept using
every endpoint outside this library with its existing token. The warning
names the middleware to add.

### Added — `gdpr.W016`: a requested notification type is not registered

When stapel-notifications is installed in the same process and does not
register a type this library requests (`gdpr.dsar.received`,
`gdpr.dsar.opened`, `gdpr.export_ready`, `gdpr.inactivity_warning`,
`gdpr.inactivity_closed`), the letter is dropped as unknown — the statutory
DSAR acknowledgement among them. Notifications below 0.28.0 lack the two DSAR
types. Silent when notifications runs in another service: it cannot be asked
from here.

## [0.8.2] — 2026-09-18

### Fixed — an erasure remembers the address, not the placeholder it wrote

A completed account erasure left **two** `ReRegistrationHash` rows for one
person: the digest of the address the re-registration memory exists for, and
the digest of the `deleted-<hex>@deleted.invalid` tombstone written over it.

`store_hashes` is reached from both sides of the primary-identity erasure —
once while the user row still carries the real identifier, once afterwards from
the owner that erases in the identity service. It is idempotent per digest, but
the two calls see two different values, so each wrote its own row. The second
one can never match a lookup (nobody signs up at an RFC 2606 `.invalid`
domain), and it makes any per-subject count of that compliance table wrong.

`store_hashes` now refuses a tombstone identifier. The rule lives with the
table rather than at either caller, because a rule enforced at a call site is
one the next caller does not have. Recognition is the unroutable `.invalid`
domain alone — `deleted-account@shop.example` is a real mailbox and is still
remembered.

Migration `0006` removes the rows already on file, and only the ones it can
prove: the placeholder is still on the erased user's row, so the digest is
recomputed from it and must also match that row's `user_id_was`. A subject
erased with `PRIMARY_IDENTITY_ERASURE="delete"`, or rows written under another
key, cannot be proved and are left to expire with the normal retention.

Reported as usestapel/stapel-gdpr#1, found by a deliberate erasure drill.

## [0.8.1] — 2026-09-17

### Changed — one definition of what "erased" means

`_anonymize_identity` delegates to `stapel_core.gdpr.identity.anonymize_identity`,
and the two field lists are now the same objects rather than two equal copies.

This module anonymises the identity-owning service's user row; core's
`identity_mirror` owner anonymises the copy every consuming service keeps. They
were two implementations of the same rule, held together by a test comparing
two lists — which notices drift rather than preventing it, and only on the day
somebody runs it.

core owns the rule because core creates the rows it applies to. An erasure has
to leave the primary row and every mirror of it in the same state, or "erased"
means one thing in the identity service and another everywhere else.

Floor raised to `stapel-core>=0.80.1`. 0.79.0 introduced the mirror owner;
0.80.1 is the first version that boots with it, because 0.79.0 registered it
without a `user.merged` handler and `lifecycle.E001` refuses that combination.

## [0.8.0] — 2026-09-17

Minor, not patch: a write that used to succeed now raises.

### Fixed — an unverified hash row is refused, not merely reported

`ReRegistrationHash.scheme` defaults to `unverified` so that a row whose
provenance nobody recorded is not mistaken for a trusted one. That made a bad
write DETECTABLE — `gdpr.E004` reports it — and detectable arrived far too
late: E004 is an **Error**, so the rows refuse the identity service's next
boot, hours after the erasure that wrote them.

Found on 2026-09-16 by a deliberate erasure drill on a live fleet, which is
the only reason it was found before three real closures came due. One erasure
produced three rows in the same second: one correct `hmac-sha256-v1` from
`store_hashes`, and two `unverified` ones from a second implementation living
in stapel-auth that digested the address with a bare **unsalted** sha256 —
recoverable from a wordlist in seconds — and named no scheme, so the model
default spoke for it. The identity service crash-looped on its next restart.

So the insert is refused. `save()` raises on an INSERT whose caller did not
say how the hash was computed, naming `store_hashes` and what the row would
have cost. Passing `scheme=` explicitly is always allowed, **including**
`SCHEME_UNVERIFIED` — that is a caller stating what it knows rather than a
default answering for one, which is what a migration backfilling old rows and
a test exercising the purge both legitimately do. The guard is on INSERT only:
a row loaded from the database and re-saved is not a caller inventing a
scheme.

Callers that omit `scheme` must move to `store_hashes()`. stapel-auth does so
in the release beside this one.

## [0.7.3] — 2026-09-16

### Fixed — a successful erasure announced itself as "not certifiable"

`_maybe_finalize` runs after EVERY receipt, so a healthy multi-owner erasure
passes through its blocker branch once per owner that has not answered yet.
That branch logged at WARNING, so every SUCCESSFUL erasure emitted

    GDPR erasure not certifiable, request stays erasing
    [subject=…]: owners without an erasure receipt: recordings

Measured on a client fleet on 2026-09-15, where a newly mounted error tracker
filed it as a compliance defect: the warning at 23:03:02.747, the last
receipt at .939, the request DELETED at .944. **197 milliseconds**, on all
thirty-four requests in that database, every one of which completed.

The cost is not noise for its own sake. An operator who sees "not certifiable"
on every erasure stops reading it, and that is precisely when the one that is
genuinely stuck arrives. So the two cases are now separated by the only thing
that distinguishes them — whether the missing receipts can still come:

* every blocker is "this owner has not answered yet" **and** every outstanding
  part is inside its deadline → in flight, logged at DEBUG;
* any registry problem (an owner nobody declared, a provider that never
  registered), or a part past its deadline → nobody is coming, still WARNING.

Nothing about the finalisation rule changed: the erasure still fails CLOSED
and still refuses to flip to DELETED without a full receipt set. What changed
is that waiting is no longer reported as failing.

## [0.7.2] — 2026-09-16

### Fixed — serve-then-delete is only free on a filesystem

Patch, on the object-store shape 0.7.0 introduced. The download serves the
archive and destroys it in the same breath. On a filesystem that costs
nothing: POSIX keeps the inode alive for the open handle, so the response
streams out of a file that no longer has a name. An object store has no such
guarantee — `delete()` there is a DELETE on the key, and a body read lazily
after it is a `NoSuchKey` handed to the subject instead of their data.

`export_store.open_archive_for_last_read` is the handle the download view
takes now: a plain open on a filesystem store (unchanged behaviour), and on
any other store the bytes are pulled into a local spool — in memory below
8 MiB, a temp file above it, freed when the response closes the handle —
*before* the object is deleted. Deployments on the default filesystem store
are unaffected; the ones this fixes are exactly the ones CONFIG.MD tells to
configure `STORAGES["stapel_gdpr_exports"]` when their web and worker
processes do not share a filesystem.

Covered by a test whose store hands out handles that go dead the moment the
key is deleted, which is what the real backend does and what a
`FileSystemStorage`-only suite can never notice.

## [0.7.1] — 2026-09-16

### Fixed — the database-contract test, against Django 6.1's new `run_checks` semantics

Test-only; no library behaviour changes. `v0.7.0` was tagged but **never
published**: CI was red on Python 3.13/3.14 (both of which resolve Django
6.1.1) for a reason that predates it, and the publish workflow's `ci-gate`
correctly refused to ship over a red CI run.

Django 6.1 changed what `databases=None` means **at the registry**, not what it
means to a check. `CheckRegistry.run_checks` now expands `None` to
`list(connections)` for a tagged run, and drops `database`-tagged checks
entirely for an untagged one. `tests/test_owner_registry.py` asserted the old
registry semantics by passing `databases=None` with `tags=["gdpr"]`, so on
Django 6.1 the checks were legitimately handed every alias and queried.

The library's contract — *a check queries only the aliases it was handed* — is
unchanged and untouched; `_db_query`'s guard was always correct. "Offered none"
is now spelled `databases=[]`, the value that has meant exactly that in every
Django version, and the contract is asserted against **every** gdpr-tagged
check rather than only `check_reregistration_hashes`, which is how the same
class of regression would be caught in `check_dsar_deadlines` or
`check_data_owner_liveness` next time.

## [0.7.0] — 2026-09-16

### Fixed — a personal-data export no longer defaults into a root the web server serves

**This is the library's default, not one deployment's mistake.** Found while
tracing storage destinations on a live fleet; no exploitation is known.

`GDPR_STAGING_ROOT` / `GDPR_ARCHIVE_ROOT` (and their namespaced twins)
defaulted to `MEDIA_ROOT/gdpr/...`. The ordinary Django/nginx shape serves
MEDIA_ROOT as static files —

```nginx
location /media { alias /media; add_header Cache-Control "public, max-age=2592000"; }
```

— so on a deployment that followed the ordinary shape, a ZIP holding
everything the system knows about a person sat at a guessable URL, served
without authentication and cacheable by every intermediary. The deployment
did nothing wrong; the default did. Three mechanisms replace it, in that
order of importance:

* **`STAPEL_GDPR["EXPORT_ROOT"]`** — its own setting, never derived from
  `MEDIA_ROOT`, defaulting to `BASE_DIR/private/gdpr` (or
  `<tmpdir>/stapel-gdpr` where a project declares no `BASE_DIR`). No ordinary
  `location /media` or `location /static` block can reach either.
  `STAGING_ROOT` / `ARCHIVE_ROOT` remain as per-directory overrides and still
  win when set, so a deployment that already moved its archives keeps working.
* **`gdpr.E013`** — an export, staging or archive root inside `MEDIA_ROOT`,
  `STATIC_ROOT` or `STATICFILES_DIRS` refuses the boot, naming the directory
  and the setting that served it. An `Error` in the same spirit as
  `stapel_core.storage.E001`, deliberately not a warning: a deployment
  publishing personal-data archives is not degraded, and a warning is exactly
  what let the old default run.
* **`stapel_gdpr.export_store.PrivateFileSystemStorage`** — the store the
  module writes through **raises on `url()`**. There is no address to guess
  and none to leak. (Plain `FileSystemStorage(base_url=None)` is *not*
  private: `base_url` falls back to `settings.MEDIA_URL`, so the obvious way
  to build a private store still hands out `/media/<key>`.)

The download itself is unchanged in shape and was already the right one: the
authenticated `POST /gdpr/api/v1/user/data-export/download` spends a
single-use token carried in the body, deletes the archive as it serves and
answers `Cache-Control: no-store, private`. The library still never hands a
subject a signed object-storage URL — a signed URL is a bearer credential to
the complete dump that cannot be made single-use or revoked. A deployment that
must use one anyway should keep the signature at **60 seconds or less**; see
CONFIG.MD, "Where an export lives".

### Fixed — an export that was READY and undownloadable

`DataExportRequest.archive_path` held an **absolute filesystem path**, and the
download view runs in a different process from the celery task that writes the
archive. Two containers off the same image both have `/app/...` and neither
has the other's bytes, so a correctly generated export answered a 500
("archive file missing") to somebody exercising data portability after being
told it was READY.

The column now holds a **key inside the export store**, and the view streams
from the store. A deployment whose processes do not share a filesystem points
`settings.STORAGES["stapel_gdpr_exports"]` at S3/GCS/a shared volume and both
resolve the same key; `gdpr.W013` says so at boot when neither a root nor a
store was named. Rows written by 0.6.0 carry an absolute path and are still
served — `export_store` treats an absolute value as legacy — so there is no
migration and no column change.

### Fixed — peer-uploaded export slices were never deleted

In microservices mode a remote data owner writes its slice of a subject's data
to `default_storage` under `gdpr/<correlation_id>/<service>/export.json`. The
orchestrator copied the bytes into the ZIP and **left the object there
forever**; on the ordinary deployment `default_storage` is MEDIA_ROOT-backed,
so those slices sat in the served root too. Each slice is now deleted the
moment it is inside the archive (only the ones this run actually staged — a
key the `EXPORT_BUCKET_PREFIX` gate refused belongs to somebody else and is not
ours to delete), and `DataExportPart.bucket_path` is cleared with it.
`gdpr.W014` reports the remaining exposure at boot: a filesystem
`default_storage` inside a served root with at least one remote owner declared.

### What to do about archives already written under the old default

**On the two fleets this library's authors run, nothing was exposed.** Both
stands were checked before anything else shipped: neither media volume has a
`gdpr/` directory, both have zero `DataExportRequest` rows, and thirty days of
nginx logs show zero requests to `/media/gdpr` on either. The defect was real
in the default and never reached data — there was nothing to disclose and
nothing to purge. That is why the steps below are stated as precautions and
not as an incident response: they are for anyone else running the library, who
has to establish the same three facts for themselves before concluding the
same thing. A deployment that cannot check its logs has not checked them.

On every deployment that ran 0.6.0 or earlier with the default roots:

1. **Before upgrading**, decide the root: set `STAPEL_GDPR["EXPORT_ROOT"]` to a
   directory outside `MEDIA_ROOT`/`STATIC_ROOT` that the web and worker
   processes share, or configure `STORAGES["stapel_gdpr_exports"]`. Upgrading
   without doing this leaves you on a per-container default and `gdpr.W013`.
2. **Delete, do not move, `MEDIA_ROOT/gdpr/`.** Every ZIP under
   `MEDIA_ROOT/gdpr/exports` is a complete personal-data dump whose download
   window has long closed, and every directory under
   `MEDIA_ROOT/gdpr/staging` is the same data unzipped. Nothing needs them:
   `purge_expired_exports` drops the rows' `archive_path`, and a subject whose
   token is still live can request a fresh export. Deleting the tree is the
   remediation; relocating it keeps the exposure alive at a new path.
3. **Purge the CDN/proxy cache** for `/media/gdpr/*` if MEDIA_ROOT was served
   with a `public` cache header. An origin delete does not evict an
   intermediary's copy.
4. **Check the access logs** for hits under `/media/gdpr/` from outside your
   own IPs. This is the only evidence that exists either way; a personal-data
   breach is notifiable under Art. 33 within 72 hours of becoming aware.
5. Also delete leftover peer slices under `MEDIA_ROOT/gdpr/<correlation-id>/`
   in microservices mode — those predate the purge added here.

### Minor, not major

The setting default changes meaning and `archive_path` changes what it holds,
so it is not a patch. It is a minor rather than a major because no HTTP path,
request or response shape moves, `docs/schema.json` is unchanged, rows written
by the previous version keep being served, and no migration runs. The one way
a deployment can be refused where it previously started is `gdpr.E013` — which
is the point of the release.

## [0.6.0] — 2026-09-11

### Added — a budget on the three doors that start work or send mail on request

Security audit 2026-09-11, L-6. `POST /gdpr/api/v1/dsar` is `AllowAny` and has
to be: a public privacy form is the channel a regulator expects to find, and it
cannot require a login. Its only stated protection was `@captcha_protected`,
which is a **no-op when no captcha backend is configured** — the state of the
deployments the audit looked at. The intake was therefore an unauthenticated
mail trigger: anybody could make the instance send an acknowledgement to any
address and grow `DsarRequest`, at request speed, for as long as they liked.

`stapel_gdpr.throttling` is a rolling hourly budget per caller, spent BEFORE
anything is recorded or mailed — a refused knock leaves no row and sends no
acknowledgement — answering the fleet's `error.429.rate_limit` envelope with a
retry-after. It covers three scopes, each with its own counter: the DSAR
intake, `AccountCloseView` and `DataExportRequestView`.

* **`INTAKE_RATE_LIMIT_PER_HOUR`, default 10.** `0` disables every budget here.
* **Keyed on the account when there is one, else on
  `stapel_core.netintel.client_ip`** — the deployment's own answer to "who is
  calling", the same value its other IP-keyed controls use. Deliberately not
  DRF's `ScopedRateThrottle`: that keys on the whole `X-Forwarded-For` unless
  `NUM_PROXIES` is set, i.e. on a header the client writes first and can
  rotate. A shared office NAT is one address and many people, which is why an
  authenticated caller is budgeted per account instead.
* **Fails open on a cache failure.** A statutory intake that an infrastructure
  fault turns into a refusal is worse than the abuse this caps.
* `429` is declared on all three operations, so `docs/schema.json` moves and
  the react pair regenerates.

Minor rather than patch: a request that used to be answered can now be
refused, and a deployment that wants the old behaviour says
`INTAKE_RATE_LIMIT_PER_HOUR: 0`.

## [0.5.10] — 2026-09-10

### Fixed — every view a guest passes now says so, and the sweep asks the gate instead of reading it

Patch. No URL, request or response shape changes; five views gain a
`stapel_anonymous_access` declaration and the module's guest sweep is
rewritten to run the permission stack instead of inspecting it.

0.5.9 declared the two erasure read views after `stapel_core.adoption.W002`
named them. Re-auditing every view in `views.py` against the same two shapes —
*a guest passes the gate* and *an id from the URL is not scoped to the caller*
— found the second shape nowhere (every remaining lookup is keyed on
`request.user.pk`, the only path parameters left are `<int:dsar_id>` and the
internal part-ready hook, both staff/service-gated), and the first shape in
**five more views** that W002 cannot see:

* `DataExportRequestView`, `DataExportStatusView`, `DataExportDownloadView`,
  `AccountCloseView` — a guest belongs here (its account holds rows of its own
  and closing it is the one erasure a guest can ask for) and every lookup is
  keyed on `request.user.pk`: `ANONYMOUS_ALLOWED`;
* `ErasureRequestView` — the gate is `erasure_authorized` in the body, the
  host's `ERASURE_AUTHORIZER`, staff-only until a host replaces it:
  `ANONYMOUS_DENIED`.

**Why the check was silent on them.** `stapel_core.adoption` reads a view green
as soon as any second permission class stands beside `IsAuthenticated`, on the
argument that a second class is a more specific statement than "is logged in".
`AccountNotClosed` is not: it asks whether an account is being erased, an
orthogonal question every guest passes. Those five views carry
`[IsAuthenticated, AccountNotClosed]`, so the module's whole user-facing
surface sat in the check's blind spot while the two views without the
companion were reported.

`test_every_view_a_guest_passes_says_so` closes it here: for each view this
module routes to, it runs the real permission stack against an unauthenticated
caller and against a guest session, and requires a declaration from any view
that refuses the first and admits the second. A view that admits both is
public and the axis says nothing about it. The test is red on 0.5.9 with those
five names.

`test_one_account_cannot_read_anothers_erasure` pins the other shape at the
HTTP boundary for a full account, next to the guest walk 0.5.9 added: a
neighbour asking for someone else's `<int:request_id>` gets 404 with
`error.404.gdpr.erasure_not_found`, never 403 — the id space must not answer
"this one exists".

## [0.5.9] — 2026-09-10

### Fixed — the two erasure read views say what they mean by a guest, and refuse an erasing account

Patch. No URL, request or response shape changes; two views gain a permission
class and a declaration, and one predicate moves out of a view body.

`stapel_core.adoption.W002` reported `ErasureStatusView` and `MyErasuresView`
on a live stand: their whole gate was a bare `IsAuthenticated` while the
`AUTH_ANONYMOUS` axis was on, and a guest session is authenticated. The check
reports silence, not a hole — and here there was no hole. `ErasureStatusView`
already scoped its `<int:request_id>` lookup to the caller (own row, or the
`ERASURE_AUTHORIZER` authority that could have opened it) and answered 404
otherwise; `MyErasuresView` already filtered on `requested_by`. Nothing
enumerable, then or now.

What was actually wrong is what the silence hid:

* **Guests were admitted by accident, not by decision.** They belong here — a
  guest session can close its own account, and that closure's erasure carries
  the guest's pk — so both views now say so with
  `stapel_anonymous_access = ANONYMOUS_ALLOWED`, and the scope that makes it
  safe is named in the class docstring instead of implied.
* **`AccountNotClosed` was missing.** `guards.py` claims that permission is
  "already applied to every user-facing view in this module"; these two were
  the exceptions. An account past its grace and in DELETING could still list
  and read erasures while its export and closure siblings refused it. Any
  deployment running `AccountClosureGuardMiddleware` never saw the gap; the
  module now holds the invariant on its own.
* **The ownership test lived inside a view.** It is now
  `guards.erasure_visible(request, erasure)` beside `erasure_authorized`, with
  `guards.own_erasures(request)` for the list — one place the answer lives, and
  the next view that reads an erasure by id inherits it.

`tests/test_erasure_visibility.py` exercises a real **guest session** (a user
row with `is_anonymous=True`, which passes `IsAuthenticated` — not
`AnonymousUser`, which does not): a guest reads its own erasure, 404s on
another user's id and on a platform-started one, and lists only its own. Five
of its ten tests fail on 0.5.8.

The sweep is a gate, not a grep: `test_every_gdpr_view_has_taken_a_position_on_guests`
runs `stapel_core.adoption`'s check over this module's whole URL surface with
the axis forced on, so the next undeclared view fails the suite instead of
surfacing in somebody's production `manage.py check`.

`docs/schema.json` moves for the two docstrings and the permission line, plus
one `error_language` help-text string that comes from the current stapel-core.

## [0.5.8] — 2026-09-08

### Fixed — the refusals no view raises answer the fleet envelope

Patch, no API change, no schema change, no dependency change. One shipped file
moves: `_codegen_settings.py`, whose non-contract branch returned
`rest_framework = None` and therefore built settings with **no**
`REST_FRAMEWORK` dict at all. `conftest.py` wrote its own settings with the
same hole.

A settings module that writes its own `REST_FRAMEWORK` must carry
`EXCEPTION_HANDLER`, or DRF falls back to `rest_framework.views.exception_handler`
and every refusal **no view code raises** — 401/403 from authenticators and
permission classes, 404 from `get_object_or_404`, 405/406/415 from dispatch,
429 from a throttle — answers a bare `{"detail": …}` instead of
`{localizable_error, error, params, error_language}`. A frontend that reads
`localizable_error` finds nothing there.
`stapel_core.error_envelope.W001` (stapel-core 0.61.1) reports it.

That matters here more than most: this module's whole surface is a refusal
surface. `tests/test_api.py::TestExportAPI::test_unauthenticated_rejected`
already fired the unauthenticated POST, but asserted the status code alone —
a reading that passes with or without the handler.
`test_unauthenticated_refusal_is_the_fleet_envelope` now asserts the body, and
fails on the previous harness with
`{'detail': 'Authentication credentials were not provided.'}`.

No pre-existing test changed behaviour: all 345 pass unchanged.

The key is read off `stapel_core.testing.BASE_REST_FRAMEWORK` rather than
re-typed, and it is the only key set — DRF's own defaults stay where the
harness had them, so no permission, renderer or authentication behaviour
changes. The `contract=True` branch is untouched and the emitted contracts are
byte-identical.

All notable changes to `stapel-gdpr` are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.5.7] — 2026-09-07

### Fixed — 0.5.6 never reached PyPI

The corpus lookup 0.5.6 added fell back to importing
`stapel_translate.management.commands.load_builtin_translations` when no
sibling checkout exists — which is every CI leg — and that import pulls in
`stapel_translate.models`, a `RuntimeError` under this module's settings
because stapel_translate is not an installed app here. `test_regen` and the
corpus coverage test went red in CI while green locally, where the sibling
path was always taken. The fallback now resolves the fixtures as package data
via `importlib.resources`, which imports nothing Django-bound. Tests only.

## [0.5.6] — 2026-09-07

### Changed — the corpus-first order for error strings is now a gate

0.5.5 authored its three `closure_token_*` strings here (`origin: imported`)
because the stapel-translate corpus did not carry them, and left the corpus a
changelog note. stapel-translate 0.7.2 adopted the strings, so the three
entries in `translations/.state.json` are re-derived from the corpus and now
read `seed:stapel-builtin` like the other fifteen; `errors.{ru,es}.json` are
byte-identical to 0.5.5.

Two tests in `tests/test_error_i18n.py` make that order the rule rather than
the note:

- `test_corpus_carries_every_owned_key_in_every_corpus_language` — every key
  this module owns must be present in every `fixtures/builtin/<lang>.json` the
  corpus ships (twenty languages today, not just the `ru`/`es` catalogs here).
  The corpus is found via `STAPEL_TRANSLATE_FIXTURES`, a sibling checkout, or
  the installed `stapel_translate` package — and a missing corpus fails the
  test rather than skipping it, so CI installs `stapel-translate`.
- `test_owned_keys_are_seeded_from_the_corpus` — no owned value may carry
  `origin: imported`. A string authored on this side to get past coverage is
  exactly the string the corpus never learns about.

A new gdpr error key therefore lands in stapel-translate first, releases
there, and only then passes here. Tests, CI and provenance only: no code,
schema or migration changed.

## [0.5.5] — 2026-09-07

Closing an account no longer locks the person out of the grace period the
closure just promised them.

### The incident

Found on a live stand running 0.4.2; the code path was unchanged through
0.5.4. `POST user/account/close` answers `202 {"status": "grace",
"grace_ends_at": ..., "can_cancel": true}` — and, in the same transaction that
records the closure, revokes every session and access JTI of the subject. That
revocation is correct and stays: a closure that leaves pre-closure tokens alive
is the defect `lifecycle.revoke_sessions` exists to refuse.

But the only credential the caller held for `GET user/account/close/status`
and `POST user/account/cancel-close` was the session that call had just
destroyed. Both answered **401 to the very token that closed the account**.
The app that offered the 30-day grace could neither show it nor undo it, and
the body it had just rendered said `can_cancel: true`.

Logging back in is not the way out either: closure deactivates the user, and
Django's `ModelBackend` refuses an inactive account. The docstring's "can be
cancelled by logging in during the grace period" was true only on a host whose
auth backend authenticates deactivated users.

Nothing was red. Every endpoint behaved exactly as written, each on its own —
the defect lived in the seam between them, which is where the fleet's
production defects keep living.

### Added — a capability that survives the revocation

- **`stapel_gdpr.closure_token`** — `make_closure_token` / `read_closure_token`
  and the `X-Closure-Token` header name. A `django.core.signing` value: an HMAC
  over `{closure id, subject, exp}` with the project `SECRET_KEY`
  (`SECRET_KEY_FALLBACKS` honoured on read, so a key rotation does not strand a
  grace period). Nothing is persisted — there is no second credential table to
  leak, purge, or forget.
- **`ClosureStatusDTO.closure_token`** — returned **once**, with the 202 that
  starts the closure, and `null` on every other response. A status poll that
  re-issued it would turn a spent credential into a renewable one.

It is a capability, not a session. It authenticates nobody, it is accepted by
the closure status and cancel endpoints only, and only for the closure it
names; `exp` is that closure's own `grace_ends_at`, so it dies exactly when the
cancellable window does. Header only, never a query string — the rule the
export download token was moved to in 0.4.0, for the same reason.

### Changed — the two endpoints take either credential

`GET user/account/close/status` and `POST user/account/cancel-close` now accept
a live session **or** the token. The credential check moved from the
`IsAuthenticated` + `AccountNotClosed` permission pair into the view body,
because a DRF permission can only answer yes or no and these endpoints have to
distinguish four refusals with a registered error key each.

`GET .../close/status` also keeps answering on the token path while the account
is `deleting`/`deleted` (`can_cancel: false`). A subject watching its own
erasure run is exactly who this endpoint is for; refusing it there would
restore the blindness the token exists to remove.

### Added — three error keys

- `error.401.gdpr.closure_token_invalid` — not signed by this project.
- `error.401.gdpr.closure_token_expired` — the grace period is over; the
  erasure is under way and the account cannot come back (`contact_support`,
  not `reauthenticate`: there is nothing to log back into).
- `error.403.gdpr.closure_token_scope` — the token names an **earlier** closure
  of the same subject. A user may close, cancel and close again; the first
  round's token must not act on the second, and resolving "the subject's
  current closure" from a token minted for a different one is precisely the
  shortcut that would make the token a session.

No credential at all is still `error.401.unauthorized`.

### Unchanged, deliberately

- Sessions are still revoked immediately at closure, in the same transaction.
- Login during grace is still the **host's** authentication policy: the user
  stays deactivated and the closure gate still admits `closing` on purpose, so
  a backend that authenticates inactive users can still log the subject back in
  and cancel from a real session. This module does not re-enable login; on a
  stock Django backend it cannot be done, which is what the token is for.

### Note for stapel-translate

`translations/errors.{ru,es}.json` carry the three new keys as `imported` —
they are authored here because the builtin corpus does not have them yet. The
strings belong in `stapel-translate/fixtures/builtin/*.json` (all 20 languages,
per its own key-set gate); a later seed regeneration here will keep the two
existing values rather than overwrite them.

## [0.5.4] — 2026-09-07

The host's data-owner inventory is now checked against what the installed
libraries actually declare, and an erasure report stops saying **complete**
over an owner that never answered.

### The incident

A client fleet deployment listed `"profiles"` and `"cdn"` in
`STAPEL_GDPR["DATA_OWNERS"]`. Those are **app labels**. The libraries declare
`"profile"` (`stapel_profiles.erasure.GDPR_OWNER`) and `"media"`
(`stapel_cdn.erasure.OWNER`). The same settings dict omitted `video` and
`agent` entirely.

Nothing was red. A name that matches no registered provider is *inferred
remote* — indistinguishable, from this library's side, from an owner living
in another container — so `profiles` and `cdn` were given receipt slots, sat
there, and were swept to `timeout` in silence. `video` and `agent` got no
slot at all, so `_maybe_finalize` had nothing left to wait for and marked
requests `deleted`. Four stores were never asked to erase anything, for
months, and it was found by stapel-tools' ADO005 rather than by the module
whose whole purpose is to refuse exactly this.

`gdpr.E002` could not have caught it: a misspelling registers nothing, so it
has nothing to be unreachable *from*, and an omitted owner has nothing to be
absent from.

### Added — the libraries' half of the inventory

- **`stapel_gdpr.declarations`** — `installed_owner_declarations()`, the
  owner names and subject types the *installed packages* declare, read from
  three seams in order of authority: `stapel_core.gdpr.register_gdpr_owner`
  (the canonical one — the only seam that carries the name, the subject types
  and proof that the erasure path is subscribed), `GDPRProvider.section` in
  `gdpr_registry`, and the module constants `OWNER`/`GDPR_OWNER` +
  `SUBJECT_TYPES`/`GDPR_SUBJECT_TYPES` in an installed app's `erasure` or
  `gdpr` module. The last one is static — true of the installed package
  before anything is wired — and it is what makes the incident detectable.
  App labels and package names are recorded as **aliases**, because
  `cdn`→`media` is a substitution no string distance would ever find.

### Added — four boot-time checks

- **`gdpr.E009`** — `DATA_OWNERS` names an owner no installed library
  declares, *and* an installed library declares the name it was plainly meant
  to be. Names it: `"cdn" -> "media" (declared by stapel_cdn.erasure)`.
- **`gdpr.E010`** — an installed library declares an erasure owner that
  `DATA_OWNERS` does not list. This is the half with no symptom at all: no
  receipt slot, nothing to wait for, a `deleted` request over a live store.
- **`gdpr.W011`** — the same, for a name in the new
  `STAPEL_GDPR["DATA_OWNERS_OPT_OUT"]`. A deliberate exemption is a warning,
  not silence — it stays in the same place the accident would have been.
- **`gdpr.W012`** — an owner claims a subject type the host does not list for
  it, or one missing from `SUBJECT_TYPES`. The owner answers for the subjects
  that *were* listed, which is what keeps the gap invisible.

`E009` fires only when a nearest declared name exists. A name this process
cannot see is a remote owner in a microservices deployment, not a typo, and
guessing would fail every such service; that case is `gdpr.W006`'s, which
already reports an owner that never answers a probe. The whole check is
silent when no owner library is installed here.

### Added — the report stops overstating itself

The `timeout` state and the sweep that reaches it both already existed and
both were already correct. Nothing above the ORM ever showed them, so an
erasure whose owners went silent read as finished everywhere a person looked.

- `ErasurePart.unanswered` — no receipt ever arrived (`pending` or
  `timeout`). Distinct from `failed`, which is an owner that answered.
- `ErasureRequest.unanswered_owners` and `ErasureRequest.outcome` —
  `pending` / `complete` / `incomplete`. **Never `complete`** while an owner
  is unanswered or completeness was waived through
  `ALLOW_ERASURE_WITHOUT_RECEIPTS`; a `timeout` request is `incomplete`, in
  that word.
- `ErasureStatusDTO.outcome`, `ErasureStatusDTO.unanswered_owners` and
  `ErasurePartDTO.unanswered` publish it on `GET /erasures/{id}`.
- The `ErasureRequest` admin gains **Outcome** and **Never answered**
  columns, and the part inline an **Unanswered** flag.

### Added — settings

- **`DATA_OWNERS_OPT_OUT`** (`[]`) — installed owners this deployment
  deliberately does not ask. Downgrades `gdpr.E010` to `gdpr.W011` for the
  names listed. No wildcard: an exemption names its store.

Patch, not minor. The three DTO fields are additive with defaults, no
existing field changed shape, and no consumer has to adapt — the same
argument 0.5.3 made. **The 0.6.0 slot stays reserved** for the `user.deleted`
removal, which is still a fleet cutover and an owner decision, not something
an additive release may spend.

## [0.5.3] — 2026-08-24

Additive. `cancel_closure()` now emits **`user.deletion_cancelled`** — the
mirror of the `user.deletion_initiated` it undoes.

The closure path always had two halves and only ever announced one. A consumer
that reacted to `user.deletion_initiated` the way the contract asks — a
reversible reaction: suppress notifications, hide content, suspend a
membership — was never told when the user changed their mind inside the grace
period. It recovered on its next sync with the source of truth, whenever that
was, so a cancelled closure went on punishing a live account for hours.

Mutation and emit are one `mutate_and_emit()` unit: a failing emit rolls the
cancellation back rather than leaving a reactivated account nobody downstream
was told about (`test_failing_emit_rolls_the_cancellation_back`).

Payload: `user_id` (uuid string), `cancelled_at`, `trigger` — schema in
`schemas/emits/user.deletion_cancelled.json`.

Patch, not minor: nothing that existed changed shape, and no consumer has to
adapt. **The 0.6.0 slot is deliberately left alone** — `user.deleted` is
published as "removed in 0.6.0", and it cannot be removed here: stapel-profiles
still carries `schemas/consumes/user.deleted.json`, so that removal is a fleet
cutover and an owner decision, not a side effect of adding an event.

CI now also runs the Django floor (5.1, 5.2) the dependency graph declares,
instead of latest only.

## [0.5.2] — 2026-08-23

Contract triad: docs/schema.json (13 paths/15 operations under /gdpr/api/v1/)
and docs/flows.json emitted by the module's own codegen harness; two
undeclared refusals annotated (404 on GET /user/account/close/status, 403 on
GET /dsar); POST /internal/export/{id}/part-ready typed. No runtime change.

## [0.5.1] — 2026-08-23

Additive. 0.5.0 gave every subject the account's erasure machine but left one
door unbuilt: an erasure could only be opened **in-process**, through
`gdpr_orchestrator.request_erasure`. In a fleet the owner that DETECTS the need
is almost never the service running this module — stapel-recordings'
`purge_soft_deleted_recordings`, a host's delete view in another container —
and it has no import path here. The gap does not surface as an error; it
surfaces as an owner deleting its own rows on a retention schedule, outside the
per-owner receipts ledger the whole design exists to keep.

### Added — the intake other services can reach

- **`gdpr.erasure.open`** (consumed Action, `schemas/consumes/`):
  `{subject_type, subject_key, workspace_id?, requested_by?, origin?,
  idempotency_key?}` → `request_erasure`. Fire-and-forget, for a caller that
  only needs the erasure to happen. A malformed or unknown-subject payload is
  logged and dropped rather than retried forever — redelivery cannot fix a
  typo, and an Action that fails permanently occupies the consumer's retry
  budget while looking exactly like a downstream outage.
- **`gdpr.erasure.request`** (comm Function, `schemas/functions/`): the same
  payload, answering `{request_id, due_at, state}`, for a caller that must
  record the id or show a deadline right away.
- **`stapel_gdpr.client.request_erasure(...)`** — the one dotted path a
  library needs. It calls the Function when
  `STAPEL_COMM["FUNCTION_TRANSPORT"]` is configured and the in-process
  orchestrator otherwise, answering the same three values either way. At the
  default `"inprocess"` there is no RPC to make: either this process has the
  orchestrator or nobody does.
- **`stapel_gdpr.client.CommErasureClient`** — the same choice packaged as the
  object an owner library's erasure seam instantiates. A host wires
  `STAPEL_RECORDINGS = {"ERASURE_CLIENT": "stapel_gdpr.client.CommErasureClient"}`
  and that container works in a monolith and in a fleet unchanged. Duck-typed
  against the seam (`available` / `has_open_erasure` / `request_erasure`), not
  a subclass of the owner's ABC — modules never import each other, and this
  module must not become a dependency of the modules that report to it.

### Added — idempotency, because delivery is at-least-once

`ErasureRequest.idempotency_key` (migration `0005`, expand-only: a `''`-default
column and a PARTIAL unique index that ignores the empty value, so no backfill
and no window where an old writer violates the new rule).
`GDPROrchestrator.request_erasure(..., idempotency_key=...)` returns the
request that already carries that key instead of opening a second one — same
row, no second set of receipt slots, no second `gdpr.erasure.requested`
restarting every owner's deadline clock. The constraint, not the pre-check, is
the mechanism: two concurrent deliveries both find nothing and both try to
insert, and the loser's whole transaction — row, parts and outbox event —
rolls back before it returns the winner.

Empty (the default) opts out, which is right for every in-process caller and
for the restore re-queue, whose idempotency is the `(origin, source_request)`
constraint instead. `CommErasureClient` sends
`owner:<subject_type>:<subject_key>`, so an owner's daily sweep opens exactly
one erasure per subject.

Nothing existing changes: no setting was added, no signature broke, and a
deployment that never emits the new Action behaves exactly as it did in 0.5.0.

## [0.5.0] — 2026-08-23

Pre-1.0, so a minor is where breaking changes live. This one generalizes the
subject of an erasure, adds the three edges the machine never had (intake,
re-queue, the subprocessor ledger), and makes an owner's silence a finding
instead of a log line.

### Breaking

- **`AccountDeletionPart` is gone**, replaced by `ErasurePart` (FK to
  `ErasureRequest`, not to a closure; `status` → `state`, `service` → `owner`,
  `completed_at` → `receipt_at`, `error` → `note`). Migration 0004 is a
  **cutover**: the rows are carried into the new table and the old one is
  dropped in the same release, so there is no window in which both exist.
  Deploy stop-the-world. Code that imported `AccountDeletionPart`, or read
  `closure.parts`, moves to `closure.erasure.parts`.
- **`AccountClosureRequest.parts` no longer exists.** `all_remote_parts_done`
  and `unreceipted_owners` still answer the same questions, now through
  `closure.erasure`.
- **`tasks.notify_llm_providers_of_deletion` is removed** — deletion-driven,
  no deprecation window. It wrote a log line claiming to record a DPA
  obligation, which no audit could query. `subprocessors.record_subprocessor_obligations`
  writes a `SubprocessorObligation` row per processor instead, and the
  orchestrator calls it automatically when an erasure completes.
- **`GDPROrchestrator.mark_section_erased` takes `counts`** and matches on
  `ErasureRequest.correlation_id` rather than the closure's. Callers using the
  documented comm path are unaffected; a host calling the method directly with
  positional arguments still works.
- **`user.deleted` is deprecated**, not removed: it keeps firing for account
  erasures for one minor and disappears in 0.6.0. Subscribe to
  `gdpr.erasure.requested`, which carries the subject pair `user.deleted`
  cannot express.

Not breaking, deliberately: `STAPEL_GDPR["DATA_OWNERS"]` still accepts a plain
list of names, which now means `["account"]` for every entry. No host has to
touch its settings on this bump.

### Added — the subject is a parameter

`ErasureRequest(subject_type, subject_key, workspace_id, requested_by, origin,
requested_at, grace_ends_at, due_at, state, completed_at, correlation_id)` with
`queued → erasing → deleted | timeout`. A workspace, meeting, recording,
document or file now gets the account's machine: a purge SLA
(`ERASURE_SLA_DAYS`, default 30), one receipt per data owner, the same refusal
to self-certify on silence. Entities get no grace — the host already removed
them from the UI, so the clock is a purge deadline, not a waiting period.

`AccountClosureRequest` is unchanged as the user-facing grace/cancel object and
creates its `ErasureRequest(subject_type="account")` at grace end, carrying the
closure's own correlation id. **The 0.4.x HTTP surface is identical.**

`DATA_OWNERS` grows from a list of names into a map owner → subject types, so a
recording erasure waits for recordings and media and not for billing. Both
forms resolve to the same declaration; `kind`/`timeout_hours` remain available
per owner.

### Added — silence is a finding

- `probe_data_owners` (daily) emits `gdpr.owner.probe`; owners answer
  `gdpr.owner.alive {owner, subject_types}` **from the same subscriber that
  handles erasure**, so an answer proves the erasure path is consumed rather
  than that a container is deployed.
- `DataOwnerHealth` stores it; `GET /gdpr/api/v1/owners/health` (staff) is the
  table; `gdpr.W006` names every declared owner with no answer in
  `OWNER_ALIVE_MAX_AGE_HOURS` (48) at **boot**, rather than at the first
  erasure that times out thirty days later.
- `sweep_deletion_deadlines` is subject-agnostic and now flips the request too,
  emitting `gdpr.erasure.timeout {owners, ...}` so a host can alert.

### Added — DSAR intake

`DsarRequest` carries both statutory clocks (`ack_due_at` = three business
days, `resolve_due_at` = thirty calendar days). `POST /dsar` takes an
authenticated request and an anonymous one from a public /privacy form behind
stapel-core's tiered captcha policy. The acknowledgement (`gdpr.dsar.received`)
goes out inside intake and stamps `ack_sent_at` — an unmet deadline is a NULL
the sweep and the boot check can see, not an assumption that mail was sent.
Staff get `gdpr.dsar.opened` at `DSAR_STAFF_EMAILS`.

A request matched to an account is handed to the mechanism that answers it:
`erasure` to `initiate_closure` with its cancellable grace intact,
`access`/`portability` to `request_export`. An anonymous one waits for staff to
match it (`PATCH /dsar/{id}` with `user_id`) — turning an unverified email into
an erasure is a deletion oracle. `sweep_dsar_deadlines` (daily) emits
`gdpr.dsar.overdue` once per deadline; `gdpr.W008` reports the unacknowledged
queue at boot.

`gdpr.W008` rather than the `W007` the spec asked for: that id has been the
`EXPORT_BUCKET_PREFIX` warning since 0.4.x, and silently reusing a published
check id would break every deployment that silenced it.

### Added — the restore that undoes an erasure

`manage.py gdpr_requeue_after_restore --restored-from <iso>` (plus `--dry-run`)
re-arms the clock for every erasure that completed inside the restored window
(with a day of slack, since a backup's timestamp is when the snapshot started).
Idempotent by construction rather than by a flag file: the clone FKs the
request it re-runs and `(origin, source_request)` is unique, so a repeated or
overlapping run writes nothing. One line for each product's deploy README:
*after any restore, run this with the backup's timestamp.*

### Added — the subprocessor ledger

`STAPEL_GDPR["SUBPROCESSORS"] = [{"name": "openai", "window_days": 30}, ...]`.
One `SubprocessorObligation` row per processor per erasure, written when the
erasure reaches `deleted`, with the date that processor's window closes.
`ErasureRequest.fully_erased_by` is the max of our own `due_at` and every
obligation's, and the status endpoints publish it — so a product can say
"erased from our systems on X; from every processor by Y" and mean both halves.
No provider API is called: none of the ones we use has one.

### Added — HTTP

- `POST /gdpr/api/v1/erasures` — the host's hook after its own soft-delete,
  behind the `ERASURE_AUTHORIZER` callable setting (default staff-only; an
  authorizer that cannot be imported, or that raises, refuses — an ownership
  check that fails open is worse than none).
- `GET /gdpr/api/v1/erasures/{id}` — state, per-owner receipts with counts,
  subprocessor obligations, `fully_erased_by`.
- `GET /gdpr/api/v1/me/erasures` — the caller's own pending deletions.
- `POST/GET /gdpr/api/v1/dsar`, `PATCH /gdpr/api/v1/dsar/{id}`,
  `GET /gdpr/api/v1/owners/health`.

Five new error codes, declared with remediations and translated in every
language the corpus ships: `error.400.gdpr.unknown_subject_type`,
`error.400.gdpr.unknown_dsar_kind`, `error.403.gdpr.erasure_forbidden`,
`error.404.gdpr.erasure_not_found`, `error.404.gdpr.dsar_not_found`.

### Added — settings, and a registry for them

`SUBJECT_TYPES`, `ERASURE_SLA_DAYS`, `OWNER_ALIVE_MAX_AGE_HOURS`,
`ERASURE_AUTHORIZER`, `SUBPROCESSORS`, `DSAR_STAFF_EMAILS`. This module also
gains its first **`CONFIG.MD`** — every key it reads, namespaced and flat, with
a purpose, a default and the check that fires when it is unset. The registry
did not exist before, which meant `stapel-config-lint` went green by having
nothing to lint.

`get_gdpr_beat_schedule()` gains `gdpr-data-owner-probe` and
`gdpr-dsar-deadline-sweep`.

### Tests

189 → 261. Every state transition of the new machine, both `DATA_OWNERS`
shapes, `W006` (never answered / stale / silent) and `W008` (with and without a
database), requeue idempotency across repeated and overlapping windows, and the
authorizer in all five of its states — default, custom, refusing, raising and
unimportable — each failing closed.


### Added — `required_settings` in `docs/capabilities.json`

`gdpr.E001` is boot-fatal when `STAPEL_GDPR["DATA_OWNERS"]` is empty, so
installing this app without that setting produces a service that cannot start.
Nothing said so in a form a generator could read: both stapel example apps
install `stapel_gdpr` and emit no `STAPEL_GDPR` block anywhere, and the
scaffold's validator would in fact have *rejected* `DATA_OWNERS`, because it is
not a capability axis.

The artifact now declares it. `DATA_OWNERS` and `DATA_OWNERS_VERSION` each
carry a `kind` and an `example` (shape enough for a generator to emit a correct
placeholder), a `why` and the `unset_check` they prevent (prose enough for a
human). `stapel-tools` reads the section and refuses to generate a project that
installs this app with no value supplied — at generation time, not at first
boot in production.

## [0.4.2] — 2026-08-15

### Changed — `stapel-core` floor raised to 0.26.0

`docs/errors.json` carries an `owner` per entry, and only stapel-core 0.26.0
emits it. The floor stayed at `>=0.24.0`, so a consumer resolving an older
core regenerated an artifact without `owner` and the drift gate went red —
the field was declared but never required. The floor now matches the
artifact that is committed.

## [0.4.1] — 2026-08-15

### Fixed — `check_reregistration_hashes` crashed a boot smoke test

The check queried the database unconditionally and caught only
`DatabaseError`. Django's dummy backend — what it fills in when `DATABASES`
carries no ENGINE, i.e. exactly a boot smoke test run without a database —
raises `ImproperlyConfigured`, which is not a `DatabaseError`, so
`manage.py check` did not report a finding: it exited with a traceback out
of `stapel_gdpr.checks`.

Two changes, both of them Django's own convention for a database-backed
check (`django.core.checks.database.check_database_backends` is the
canonical shape):

- the check now takes `databases=None` and returns `[]` without touching
  the database when it is offered none. `migrate` and
  `manage.py check --database <alias>` pass the aliases; everything else
  passes `None`. **This changes when `gdpr.E004` is reported**: a plain
  `manage.py check` no longer runs the query (the check has carried the
  `database` tag since it was introduced, which is what that tag means).
  Deploy pipelines that want it either pass `--database default` or get it
  from `migrate`;
- when a database *is* offered, it is queried per alias — routed with
  `router.allow_migrate_model`, so an alias that does not hold the model is
  skipped — and an unreachable or unconfigured one degrades to silence
  instead of an exception. `ImproperlyConfigured` joins `DatabaseError` in
  the handled set.

`gdpr.E004` itself is unchanged, and still reports every
`ReRegistrationHash` row written outside `store_hashes`; its message now
names the alias it counted them in.

## [0.4.0] — 2026-08-14

### Added — this module ships its own localized error catalogs

`translations/errors.{ru,es}.json` plus the `translations/.state.json`
provenance sidecar, generated and gated by `tests/test_error_i18n.py` through
the `stapel_core.i18n` contour (regenerate with
`STAPEL_REGEN_ERROR_I18N=1 pytest tests/test_error_i18n.py::test_regen`).

Since stapel-core 0.22.0 a package may only translate the keys it **owns**, and
since 0.23.1 a reader resolves a key it does not own from the **owner's**
catalog. This module owns ten `error.*.gdpr.*` keys and shipped no catalog at
all, so every consumer's localized error reference fell back to English for
them — no consumer could fix that on its own side, because the writer that
would have to place the text is scoped out of those keys. Concretely,
stapel-auth's `docs/errors.{ru,es}.md` rendered `_(en)_` rows for the three
keys the 2026-08-11 wave added (`error.403.gdpr.account_closed`,
`error.410.gdpr.download_consumed`, `error.503.gdpr.closure_unavailable`), and
the seven older ones only rendered in Russian because stapel-auth still carried
a pre-ownership-scoping copy of them, deleted in its 0.21.0 line.

All twenty values are seeded from stapel-translate's curated builtin corpus
(`origin: seed:stapel-builtin`; 0.6.1 is the release that added the three
missing strings), so the ten strings keep one home and nothing here is
unreviewed LLM output. `translations/*.json` joins the wheel's package data —
the catalog only resolves for a consumer if it is actually installed.

No behavior change: no code, no schema, no migration.

### Changed — requires stapel-core >= 0.24.0

The floor moved from `0.10` to `0.24.0`. This module imports no symbol that
core added in the 2026-08-11 wave — the floor moves because a guarantee made
here is only half-made without core's half of the same finding:

- **GDPR-01 is a two-repo fix.** `get_or_create_user_from_jwt` wrote the
  `is_active` claim into the local user row, so any token minted before a
  closure undid that closure when it was replayed — core's own changelog
  files that change under "a bearer token can no longer write account
  lifecycle (audit GDPR-01, P0)". What lands here defends the *read* side
  (`lifecycle.access_state` answers from the closure row, `guards` refuse a
  deleting account whatever `is_active` says); core 0.24.0 is what stops the
  *write*. On an older core the guards still hold, but the user row keeps
  being flipped back underneath them, which is not the state this release
  claims.
- `JWT_CREATE_USERS_FROM_TOKEN` now defaults to `False`, so an unknown
  `user_id` in a token no longer materialises the very row a closure just
  erased.
- `STAPEL_COMM["VALIDATE_SCHEMAS"]` is on by default instead of following
  `settings.DEBUG`, so the payloads this module emits (`user.export_ready`,
  the new `user.sessions_revoked`, `gdpr.section.erased`) are checked against
  the schemas in `schemas/emits/` in production and not only in development.

The suite passes against both cores — the difference the floor expresses is a
deployment property, not a test failure, which is exactly why it is stated as
a floor rather than left to a reader to discover.

### Security

Closes the three GDPR findings of the 2026-08-11 audit.

- **GDPR-01 — closure was reversible and never erased the person.** Closure
  deactivates through `lifecycle.set_active` (model save, so activation
  observers fire) instead of `QuerySet.update`, revokes every session through
  a resolvable seam (`SESSION_REVOKER`, auto-detecting stapel-auth) or refuses
  to close at all, and erases the primary `users.User` row itself
  (`PRIMARY_IDENTITY_ERASURE`: anonymize in place, delete, or a host callable)
  with the result verified rather than trusted. "Is this account closed?" is
  answered from the closure row by `lifecycle.access_state` — never from
  `is_active`, which a JWT-to-DB user sync can write back — and enforced by
  `guards.AccountNotClosed` on every view here plus the fleet-wide
  `guards.AccountClosureGuardMiddleware`.
- **GDPR-02 — erasure completeness was assumed.** `STAPEL_GDPR["DATA_OWNERS"]`
  is now a mandatory, versioned inventory; every owner gets an
  `AccountDeletionPart` with a deadline and must return a durable
  `receipt_id`. A closure reaches `DELETED` only against a full receipt set,
  a sound registry and an erased identity; missing, undeclared, failed or
  timed-out owners keep it in `DELETING`. Exports that cannot account for an
  owner are reported partial to the user (`is_partial`/`missing_services`),
  not only in a README inside the ZIP.
- **GDPR-03 — the download token was a week-long reusable bearer credential.**
  Only a SHA-256 digest of the token is stored, it is spent by one atomic
  conditional update, it travels in the POST body (URL fragment in the
  notification link, never a query string), the response is `no-store`, and
  the archive is deleted the moment it is served. `purge_expired_exports`
  enforces retention on a schedule. Re-registration hashes moved to one
  purpose-bound keyed HMAC with a per-row `scheme`; rows written around
  `store_hashes` never match, are reported by `gdpr.E004`, and are removable
  with `manage.py gdpr_purge_unverified_hashes`.

- **A remote `bucket_path` is validated before it is opened (UPGRADE NOTE).**
  A peer service's export part arrives as a storage key — over HTTP
  (`ExportPartReadyView`) or over the bus — and whatever it names was copied
  verbatim into an archive a USER downloads, with no shape check. Django's
  `FileSystemStorage` refuses traversal; an S3 backend has no such notion, so
  a compromised or merely buggy peer could pull an arbitrary key into another
  user's export. The key must now start with
  `STAPEL_GDPR["EXPORT_BUCKET_PREFIX"]`, which defaults to
  `"gdpr/{correlation_id}/"` — templated over the export's own correlation
  id, so a peer can only name a key belonging to the export it was asked
  about. Traversal, absolute and URL-shaped keys are refused regardless.
  Enforced at ingest (`mark_part_ready` refuses the part, and the export is
  honestly reported partial) **and** at open (`_download_bucket_parts`), so a
  row written before this rule or around the orchestrator is not readable
  either.
  *Upgrade:* peers that stage somewhere else must move to the prefix, or the
  deployment must state where they stage.
  *Opt-out restoring the old behaviour:*
  `STAPEL_GDPR = {"EXPORT_BUCKET_PREFIX": ""}` — accepts any key, and says so
  at `manage.py check` as `gdpr.W007`.
- **The internal callback declares the permission it enforces.**
  `ExportPartReadyView` declared `IsAuthenticated` and checked
  `IsServiceRequest` inside `post()`. The in-body check did close the
  endpoint, but the declaration is what a subclass overriding `post()`, and
  every permission introspection or audit, actually sees — "any logged-in
  user" on the endpoint that marks another service's GDPR export part
  complete. `permission_classes` is now
  `[IsServiceRequest, IsAuthenticated]`: the same requirement that was
  already effective, stated where the rest of the module states it.

### Added

- Boot-time system checks (`gdpr.E001/E002/W003/E004/W005/E006/W007`): a missing or
  stale data-owner inventory, unverified hash rows, an unusable revocation or
  identity-erasure seam, an opened export-bucket prefix, and every open
  escape hatch are reported by `manage.py check`.
- `user.sessions_revoked` comm action; `receipt_id` on `gdpr.section.erased`.
- Celery tasks `purge_expired_exports` and `sweep_deletion_deadlines`, both
  wired into `get_gdpr_beat_schedule()`.
- Named escape hatches, off by default: `ALLOW_ERASURE_WITHOUT_RECEIPTS`,
  `ALLOW_CLOSURE_WITHOUT_SESSION_REVOCATION`.

### Changed

- **Breaking:** `GET user/data-export/download` is gone; the token is spent
  through `POST` only.
- **Breaking:** a deployment must declare `DATA_OWNERS` and provide a session
  revoker, or closures fail loudly (HTTP 503) instead of silently leaving data
  and live tokens behind.

## [0.3.12] — 2026-08-02

### Added
- `docs/llms.txt` — the fifth contract artifact, an agent-sized slice of the
  hand-authored `docs/capabilities.json`, wired into `make contract` /
  `make contract-check` (badge-canon §3). `docs/capabilities.json`'s
  `version` field resynced to `pyproject.toml` (it had drifted to 0.3.10
  across the 0.3.11 release).
- Badge canon in README (CI/coverage/pypi/downloads/python/license),
  `migration-lint` uncommented in CI now that stapel-tools is on PyPI,
  classifier 3.14.
- CI matrix now tests Python 3.14 (the version actually in production),
  alongside the existing 3.11-3.13.

### Fixed
- `docs/capabilities.json`, `docs/flows.json`, `docs/errors.json`,
  `docs/llms.txt` and `CONFIG.MD` now ship in the wheel via `package-data`
  (#184); previously repo-only, invisible to `--from-installed` tooling.

### Tests
- `test_consumer.py` passes `--allow-in-process` explicitly where the
  publisher and consumer really are the same process, documenting the
  legitimate exception to core 0.14.2's in-process-bus consumer guard.

## [0.3.10] — 2026-07-17

Fleet follow-up to stapel-core 0.12.0 (legacy shim sweep — dropped
`django.{utils,jwt_provider,authentication}` shims, IRON_HOST, flat CAPTCHA,
JWTStatusView flat user block). No source changes needed: stapel-gdpr does
not touch any of the removed surfaces. Full suite green (107 passed) against
core 0.12.0.

### Changed
- `stapel-core` dependency ceiling `<0.12` → `<0.13`.

## [0.3.9] — 2026-07-17

### Removed
- Legacy sweep: two dead unassigned expressions in
  `tasks.check_inactive_accounts` (`now - timedelta(days=365 - 60)` /
  `... - 14)`) — leftovers of a refactor; the warning cutoffs are computed
  inside the loop. No behavior change, no public surface touched.

## [0.3.8] — 2026-07-17

### Changed
- `stapel-core` ceiling raised `>=0.10,<0.11` → `>=0.10,<0.12` (core 0.11
  fleet re-pin: default bus, nav, config-checks, error params/language —
  additive for modules). Suite green against core 0.11.2 (incl. the `s3`
  extra), no code changes needed. Unblocks `stapel-tools` v0.11.0's publish
  (its resolver conflict was this repo's `<0.11` ceiling).

## [0.3.7] — 2026-07-16

### Changed
- **v1 canon sweep §60** (api-versioning.md §2, §6): `urls.py` renamed to
  `urls_v1.py` (paths inside unchanged); the new root `urls.py` mounts it
  under `v1/`, so hosts including `stapel_gdpr.urls` under `.../api/` now
  serve `/<mount>/api/v1/...`. Bare `/<mount>/api/...` paths no longer exist
  (no live external consumers; sweep happens before the §3 gates are on).
- Lint hygiene to a clean `stapel-verify`: `ERR_400_BAD_REQUEST` /
  `ERR_403_FORBIDDEN` constants instead of raw strings (R005), explicit
  `# noqa: R007` on the documented endpoints not yet attached to flows.

## [0.3.6] — 2026-07-16

### Fixed
- **`user.export_ready` is now actually emitted.** The emit schema
  (`schemas/emits/user.export_ready.json`) existed but the code only sent
  the `gdpr.export_ready` email notification — no comm event ever left
  (2026-07-16 "silent contract lie" audit). Archive assembly now emits
  `user.export_ready` (`user_id`, `request_id`, `download_expires_at`) in
  one `mutate_and_emit()` outbox unit with the READY flip + download-token
  write: a failing emit rolls READY back, so consumers are told about
  exactly the exports that exist. The email stays best-effort.
- **EMIT002 (outbox atomicity):** `initiate_closure()` and `execute_deletion()`
  swallowed a failing `emit()` behind a broad `except Exception: logger.error(...)`
  — the closure row (+ user deactivation) or the `local_erasure_done` flip
  could commit while the `user.deletion_initiated` / `user.deleted` action
  silently never went out (the categories C1 bug, on the GDPR erasure path —
  remote services rely on `user.deleted` to erase their own section). Both
  sites now join their mutation and the emit into one `stapel_core.comm.mutate_and_emit()`
  unit: a failing emit rolls the mutation back and propagates instead of being
  swallowed. `tasks.py`'s callers (`check_inactive_accounts`,
  `process_expired_grace_periods`) already wrap these calls in their own
  `try/except` and retry on the next scheduled sweep — local erasure is
  idempotent, so re-running `execute_deletion()` is safe.
  `emit_check` (`stapel_core.lint.emit_check`) is now clean on this module.

### Changed
- Admin-suite AS-5: `@access.ops` on `DataExportRequest`, `DataExportPart`,
  `AccountClosureRequest`, `AccountDeletionPart`, and `ReRegistrationHash` —
  their state machines are owned entirely by `GDPROrchestrator` / scheduled
  tasks and were never meant to be hand-edited through the admin (MODULE.md
  already said so in prose: "Do not flip `AccountClosureRequest.status` or
  `AccountDeletionPart` rows directly"). `LegalHold` stays undecorated
  (`business`) — placing/releasing a hold through `LegalHoldAdmin` is a real
  staff workflow. `AccountClosureRequestAdmin`, `DataExportRequestAdmin`, and
  `ReRegistrationHashAdmin` now subclass `stapel_core.django.admin.base.StapelModelAdmin`;
  `ReRegistrationHashAdmin` additionally pins `secret_fields = ('hash_value',)`
  to mask the PII hash. Class attribute only — no migration.

## 0.3.4 — 2026-07-06

### Changed
- Pinned `stapel-core` to the `>=0.8,<0.9` window (library-standard §7.1: one
  minor window; floor `0.8.0` is published on PyPI — no pin into the void).
- CI: added the release-track job (library-standard §7.4) — installs the package
  the way an end user does (`pip install .`, dependencies resolved from PyPI
  strictly by the declared pins, no git-main core, no editable siblings), asserts
  `stapel-core` resolves inside the `0.8` window, and runs an import smoke.
  Advisory (continue-on-error) until the whole stapel graph is on PyPI; becomes
  the blocking precondition for a `vX.Y.Z` tag once it is.


## 0.3.3 — 2026-07-06

### Packaging
- `[project.urls]` added, trove classifiers completed (MIT/OSI, Python 3.13,
  `Typing :: Typed`, OS Independent, `3 :: Only`, Development Status) and a
  `[tool.ruff]` lint section added (single source shared with the git
  hooks/CI). Tests were already excluded from the wheel/sdist `packages`.


## 0.3.2 — 2026-07-05

### Changed
- OpenAPI: `@extend_schema` annotations for the AccountClose, AccountCancelClose,
  DataExportRequest, and DataExportDownload views now reflect the real contract —
  truthful error responses (`StapelErrorSerializer` for 404/409/410/425),
  `request=None` on body-less POSTs, an explicit `token` request body / query
  parameter for the download endpoints, and a binary (`application/zip`) 200
  response for the archive download. Resolves the drf-spectacular "unable to
  guess serializer" errors. No runtime behavior change.

## 0.3.1 — 2026-07-04

### Added
- `MODULE.md` — agent-facing extension-point map (part of the July 2026
  framework-wide documentation sweep). No functional changes.

## 0.3.0 — 2026-07-03

No functional changes — version alignment with the Stapel 0.3
release train; stapel-core dependency now `>=0.3.0,<0.4`.


## [0.2.0] - 2026-07-02

First functional release.

### Added
- Data export (GDPR Art. 15/20): request, async assembly from local providers
  and remote services, per-section `DataExportPart` tracking, 24h deadline
  sweep with partial archives, 7-day download links.
- Account closure (GDPR Art. 17): 30-day grace period, cancellation,
  orchestrated erasure across local `GDPRProvider`s, `user.deleted` /
  `user.deletion_initiated` comm actions.
- `AccountDeletionPart` — per-remote-service deletion confirmation tracking,
  mirroring `DataExportPart`. Expected services come from
  `STAPEL_GDPR["REMOTE_DELETION_SERVICES"]`; services confirm by emitting
  `gdpr.section.erased` `{user_id, correlation_id, service}`. A closure flips
  to `DELETED` only when local providers succeeded and every expected remote
  part is confirmed.
- `LegalHold` model + admin: closure initiation, deletion execution and
  retention cleanup refuse to touch data of users under an unreleased hold
  (`error.409.gdpr.legal_hold` on the API).
- Re-registration detection: on deletion execution, salted SHA-256 hashes
  (`STAPEL_GDPR["REREG_SALT"]`, defaults to `SECRET_KEY`) of the user's email
  and phone are stored in `ReRegistrationHash` before erasure;
  `stapel_gdpr.reregistration.is_reregistration(email=..., phone=...)` is
  exported for auth signup flows. Hashes are retained 24 months.
- `stapel_gdpr.conf.gdpr_settings` (`STAPEL_GDPR` AppSettings namespace):
  `REMOTE_DELETION_SERVICES`, `REREG_SALT`, `STAGING_ROOT`, `ARCHIVE_ROOT`.
- Download endpoint additionally accepts an Authorization-bound `POST` with
  the token in the body (keeps it out of access logs).
- Test suite (pytest + pytest-django, in-memory bus, in-process comm).
- `py.typed` marker.

### Changed
- **Breaking:** `DataExportRequest.user_id`, `AccountClosureRequest.user_id`
  are now `UUIDField` (framework users have UUID primary keys); event schemas
  declare `user_id` as `string`/uuid. Initial migration regenerated — no
  installed base at 0.1.0.
- `AccountClosureRequest.user_id` is no longer unique — a user may close,
  cancel, and close again; the orchestrator guards active closures instead.
- Export staging/archive directories default under `MEDIA_ROOT/gdpr/`
  (previously `/tmp`) and are created with `0700` permissions; the staging
  directory is removed after the archive is assembled.
- Archive assembly is serialized with `SELECT ... FOR UPDATE` and a new
  `ASSEMBLING` status so concurrent part completions cannot build the zip
  twice.
