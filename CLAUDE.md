# administrative-document — working notes for Claude

OptimCE administrative annexe (FastAPI + NATS worker, async SQLAlchemy 2.0).
Files the CRM's changes into the regulator's procedures (a generic engine and
regulator plugins; CWaPE today), tracks them through a journaled lifecycle,
derives their deadlines, and **generates the mandated forms** by rendering registered template
bundles through `document-generation`. Read `README.md` for the domain.

## Layout
- `api/admin/` — the procedures routes (`/admin`, see below). `api/administrative_document/` — what stays outside them: generation (prefill, generate, render status, a version's file), `/filings/mine`, the template registry, the operations; `routes` → `service` → `repository` + `mappers`/`schemas`/`deps`.
- `domain/` — pure, session-free: `prefill` (CRM → render payload), `cwape_labels` (CRM codes → the regulator's exact vocabulary), `regions`.
- `ports/` — `crm_core*` (read-only CRM), `document_generation*` (async NATS render), `events`, `providers` (which adapter backs the port — framework-free on purpose, see `worker/` below).
- `worker/` — `dispatcher` (consumers) → `core_events`, `generate.process_generate`, `docgen_results.process_docgen_result`; all callable directly in tests via injected sessions; `scheduler` = the 06:00 Brussels tick, which runs `engine_jobs`.
  - **`Dockerfile.worker` has NO fastapi/uvicorn/starlette** (it installs `requirements/worker.txt`) **and no `api/`**: nothing the worker runs lives there since the July sweep went. Providers come from `ports/providers.py`, and `UPLOAD_MAX_BODY_BYTES` lives in `shared/const.py` because `core/middleware/request_limits.py` imports starlette. This is invisible locally, where `.venv` has everything; it shipped once and crash-looped 62 times. `tests/test_worker_import_graph.py` pins the import graph, refuses a worker import of `api`, and checks the Dockerfile's `COPY` list.
- `document-templates/` — the bundles (official CWaPE files + manifests). See its README.
- `scripts/sql/schema.sql` — raw DDL (NO Alembic). `shared/models/local_models.py` mirrors it.
  Released, so a change also needs a forward migration in `scripts/sql/migrations/`
  (read its README: `schema.sql` self-inserts version 1 only, on purpose).
- Procedures engine (espace administratif, `docs/specs/espace-administratif.md` in
  the monorepo): `procedure_definition` is a projection of the plugin's YAML;
  `change`, `processed_event`, `module_activation`, `working_calendar`,
  `correspondence`. July dossiers were converted by migration 0003, and 0004
  made every dossier, piece and deadline engine-shaped (NOT NULLs, strict
  CHECKs); the July lifecycle code is gone. The July columns that 0003 (and the
  migrator's released 002) still touch on a fresh install stay, dead:
  `dossier.dossier_type`, `deadline.recurring`, `deadline_rule`'s July columns.
- `engine/` is generic and **never imports `regulators/`** nor names a regulator
  (`tests/engine/test_boundary.py`: AST, a subprocess import with `regulators`
  refused, and a grep). The contract is `engine/contracts.py`; plugins import
  it; `regulators/registry.py` lists them and the entry points hand `REGISTRY`
  in. Engine tests use `regulators/testing/fake.py`, never a real plugin.
  `regulators/README.md` explains adding a regulator. CWaPE (`regulators/cwape/`)
  is the only real one; its tests live in `tests/regulators/cwape/` (not in
  the plugin: the images copy `regulators/`, and the DB fixtures are here).
  Its catalogue must keep agreeing with migration 0003's reservations:
  `tests/test_migration_0003.py::TestTheCatalogueSyncsOntoIt` syncs the real
  plugin onto a converted July world.
- **Plugin files are the source, the DB their projection.** One YAML per
  procedure VERSION (`<CODE>.v<N>.yaml`) plus `calendar/<REGION>.yaml`.
  `engine/catalogue_sync.py` runs at startup in the API AND the worker
  (advisory xact lock `0x0AD30002`): it inserts, fills a row 0003 reserved,
  refreshes labels in place, and REFUSES a released version whose content
  changed — `content_sha256` excludes labels, so a typo fix is not a bump. A
  refusal stops the process on purpose. Runtime reads the in-memory catalogue
  and calendar; the tables are for FKs and SQL.
- **Core events → procedures** (`engine/routing.py`): `worker/core_events.py`
  binds ONE durable to the core's `CORE_EVENTS` stream (`core.evt.>`, owned by
  crm-outbox-relay; never declared here), `max_ack_pending=1` so events file in
  stream order across replicas. Every event lands in `processed_event` (the
  idempotency key), even when nothing is filed. Activation is read from the
  CRM on EVERY event (`ports/crm_engine.py`), no cache; `module_activation`
  periods are reconciled from it (`engine/activation.py`). A change counts as
  filed only while a LIVE procedure (draft, ready, sent) or a deferral carries
  it: a meter added again after a refusal, or after its removal went in force,
  is filed again. A deferral carries a change only while it waits on an OPEN
  draft: one stranded on a closed procedure (the old code's) carries nothing.
  An addition is never "already reflected" while the last
  change that still counts about the meter (cancelled, excluded and refused
  ones carry nothing, nor does the baseline's APPLIED record of a meter, which
  describes the photo: `photo.recorded`) is its removal, in a draft, deferred
  on one, sent or in force (`routing._leaving`: after `asked()`, before the
  baseline photo, the procedures and the core). A meter's change whose inverse
  is the last live change about the meter, in an open draft, goes to THAT draft
  whatever its procedure (`filing._paired`): a comeback never lands in the operation's
  authorisation request while its exit waits in a modification. A change
  cancels its inverse in an open draft, deferred or not, only when it takes back the same move (`filing._undoes`:
  the same `effective_date`; on another date only a deleted meter,
  `meter_deleted`; without both dates, as before). crm-backend's
  `configuration_deleted` decides nothing: it also marks the steps announced
  again after a deleted record. A meter out on one day and back on another is
  two moves, both filed. A removal already sent is followed by the addition.
  That is how crm-backend moves a scheduled change: it takes the step back on
  the date it announced, then announces it again, every event of one
  correction carrying the same `correction_id` (decision A, 2026-12-20). A
  take-back is the step ON ITS DATE, never "the latest inverse": every change
  a take-back undoes in a draft is marked `taken_back` (`deferred`: was it),
  and a step announced again with that id takes the step of the same kind on
  the same day, else the one the earliest take-back of that kind cancelled
  (the moved step: crm-backend takes back from the first changed one); only
  a deferred one is filed DEFERRED with the original deferral
  (`filing._taken_back`; `deferral_carried` in its payload; audit
  `administrative_document.change.deferral_carried`, written by the worker
  after its commits from `RoutingResult.notes`). A change that takes back a
  step already sent announces nothing again. A step announced again whose
  take-back waits in a draft or cancelled it there is never "already
  reflected" (`filing.step_announced_again`, read first by the routing). Without an id (an older
  crm-backend) it comes back attached, audited `deferral_lost`, only from the
  same transaction (same `detected_at`): a meter added by hand later inherits
  nothing. crm-backend takes back every step from the first changed one to
  the end of the meter's timeline (latest first), then announces them again:
  a step announced again unchanged in the same correction cancels its
  take-back wherever it sits in the draft (`filing._twin_take_back`), and
  the original, sent or in force, stays, now ordered where it was announced
  again (`announced_again`, read by `steps.place_of`). A step is told apart by
  its day (`routing._known_step`): taking back one the GRD never heard of
  (excluded, refused, lapsed) files nothing and marks it `left_the_crm`; within
  a correction, a step is new or known by where the GRD has the meter just
  before its day, and one that corrects a step whose corrective never reached
  the GRD takes back what the GRD has instead (`steps.held_instead`). What
  the GRD has, will have or never heard of is `engine/steps.py`, nowhere else.
  The step filed beside its own take-back carries `corrects`:
  `lifecycle.bound_to` defers, excludes and cancels both halves together and
  leaves what answers them; any other change takes its answer along, whatever
  the reason (decided 2026-12-24).
- **A correction is told to the core once.** crm-backend marks the last event of
  a correction in each operation (`correction_last`); until it, `route` files
  and leaves `RoutingResult.to_sync` empty, and a draft emptied midway is not
  cancelled (`filing.settle_correction` does both at the end, for every
  procedure the correction touched). Midway the meter stands where nobody put
  it. A meter moved between two operations is corrected in both: the core is told
  once both are over (`processed_event.ends_correction`, `routing._elsewhere`).
  An event replayed after the last one completes the correction again. Without
  the field (an older crm-backend): after each event, as before.
- **A worker that dies before telling the core** tells it when the event comes
  back: `processed_event.to_sync` keeps the procedures left, in the filing's own
  commit (`worker/core_events._tell`).
- **A draft holds only what changes something for the GRD**
  (`engine/tidying.py`, its docstring is the rule). Once a correction is
  complete, after a refusal, a lapse or an exclusion, and once a draft was sent
  or cancelled: a step that puts the meter where the GRD has it already is
  excluded (`changes_nothing`, or `addition_refused` for the exit of a refused
  entry), and so is a take-back that tells nothing; the GRD's step then stays,
  and is taken back the day it would count again. A step the GRD keeps after
  refusing its correction takes its place by its day in the sequence
  (`_back_in_place`). What waits with a deferred
  step is one rule too (`steps.waits_for`): what would tell the GRD nothing as
  long as that one is not notified. Do not decide either anywhere else.
  A step without a day (an answer an older version filed) stands before every
  dated one the core announced after it (`steps.leads`); the drafts of a meter
  with one that does not are left as they are.
- **What the baseline's photo finds of a meter is a step of it**
  (`engine/photo.py`, its docstring is the rule): a `change` PENDING on the
  baseline procedure, born with the photo, on the meter's day in the CRM
  (`steps.PHOTO_DAY`; its `effective_date` stays the manager's). The core's
  events are filed against it at once; the answer decides of that step alone, so
  it comes to the same whenever it is given, also once a draft was marked as
  sent. Nothing reads a PENDING change as filed: neither the badges nor the
  procedure's detail. What can happen meanwhile is played by
  `tests/engine/test_baseline_matrix.py` (`baseline_space.py` says what each case
  should come to, without the engine); run it all after a change to any of these.
- **Every correction crm-backend can send about one meter** is checked by
  `tests/engine/test_correction_matrix.py`; which shapes, and what each should
  come to, is `correction_space.py`, which knows nothing of the engine: a book
  of what the GRD is told, compared with the engine after every act. A fixed
  sample by default; run them all after a change to the filing, the routing, the
  timeline, the tidying or the notices (command under "Verify").
- Deferring, excluding or cancelling takes along
  the answer (`lifecycle.answer_of`: the next inverse change of the meter in
  the draft; on a cancel, a DEFERRED answer is excluded, never released
  alone), and a deferred pair is released together. A moved entry or exit
  already SENT gets one corrective draft (decision B): its take-back and its
  new date, side by side; an entry that takes back a sent exit carries
  `takes_back`, the sent step of its own day whatever was sent after it (no
  "meter active" notice for it). The annexe must ship before
  or with a crm-backend that corrects sent steps: HEAD skips the re-announced
  entry and leaves a lone removal. A removal is "already reflected"
  only on positive evidence (the meter's latest addition refused or lapsed, and no
  live episode in the core): before the baseline the annexe cannot know the
  meter was absent. A later `key_changed` in a draft supersedes the earlier
  one. A system draft emptied by compensation, an exclusion or a refused
  addition is cancelled (catalogue edge `draft -> cancelled`, `automatic:
  true`), unless a deferred change still waits on it: that one moves to the
  next draft when a person sends or cancels the draft. Ending an operation
  excludes the changes deferred on the drafts it cancels. Rows the old code
  stranded are repaired by `python -m worker.repair_stranded`
  (`engine/repair.py`: a dry run unless `--apply`; idempotent; under the daily
  jobs' lock; a row followed by a later change of its meter is left to a
  person). `POST …/refile` judges each step on its own day and files the two
  halves of a corrected step together (`engine/refiling.py`); never the
  take-back of a step the GRD refused too, nor a step a corrective moved. What it
  files is no event of the correction it came from (`refiling.bare`). A converted
  July draft keeps its variant. `engine/lifecycle.py` holds the step/deadline/piece
  operations the router, the API and the jobs share; realtime hints go out
  after the commit.
- **A known entry** (`engine/known_entry.py`): `operation.meter_added` with
  `already_authorised` is a meter the GRD already shares since its past day. The
  router asks `record` BEFORE `_already_reflected`; None means a procedure still
  carries the meter, and the ordinary filing decides. Otherwise nothing is
  notified: an APPLIED change, born with `effect_day`, `late_effect` (its day)
  and `late_told`, on a procedure of the plugin's `purpose: baseline` definition
  born confirmed with `metadata_json.known_entries`. NEVER on the baseline
  procedure: what is APPLIED there describes the photo (`_photo_dossiers`,
  `_photo_record`). One such procedure per community, another only for a meter
  already in it (its row there is stay 1). With a `correction_id` it moves the
  day of the entry in force on `previous_effective_date`, baseline's included,
  and drops `late_written`, so the row is written again. That procedure has no
  effect date: `effects._applied_day` reads the mark without one. Known limit: an
  entry whose exit is in force too keeps the day its ENDED row had.
- **Realtime topics** (`admin.change.detected`, `admin.dossier.updated`,
  `admin.document.ready` when a render ends, `hint.status` ready/failed,
  `admin.deadline.due`) must be in `core/realtime/envelope.py` TOPICS, which is
  byte-identical in the 4 sibling producers and mirrored by crm-backend's
  `realtime.topics.ts` (the monorepo's `scripts/check-realtime-parity.sh`
  compares all of them). An unknown topic is not an error anywhere: the
  envelope is None and nothing is published. `tests/test_realtime_topics.py`
  scans every `emit(topic=...)` here. Clients branch on `hint.status` only.
- **Baseline** (`engine/baseline.py`, `/admin/baseline`): a period opening
  (worker or API, serialised by advisory xact lock `0x0AD30003` per community)
  photographs operations/meters/keys into `module_activation.baseline_json` (a
  meter the CRM has waiting too, `not_notified` by default, and called active
  only with its date) and
  opens the plugin's `purpose: baseline` procedure (the one task). Confirming
  is core FIRST (`ports/core_effects_sqlalchemy.py`: upsert by (origin,
  subject, `episode_no`), EXCLUDE pre-checked so a 409 lists every EAN, audit row written
  there because `AuditLogService` swallows), then local, then the episodes'
  `regulatory_ref`; each step idempotent. A meter said active whose removal
  went in force since the photo is written ENDED on its last day, one whose
  removal is sent (or in force ahead of its day) LEAVING
  (`baseline.left_since_photo`): never active, never beside a pending
  comeback. A meter the photo found while the GRD had been told it was out is
  marked (`_mark_the_back`); said active, its step stops being the photo's
  record, older than any event: `_back_in_force` gives it an `effect_day` and
  renames its `baseline` marker `answered`, so that it reads as an ordinary
  entry in force after that exit. Ask `photo.recorded`, never
  `id_dossier in photos` alone. An "already sent" procedure is
  BORN at its sent step (`open_procedure(step=...)`): passing through draft would
  collide with the family's open draft. Once answered, the drafts of the meters
  something else was filed about are tidied and their badges synced at once. A
  baseline left unanswered when the module goes off is taken up by the next
  period in the same procedure, the photo taken again (`photo.carry_over`): a
  meter the CRM has is then proposed `not_notified` while the GRD has it out,
  else `active`, worked out when it is read (`baseline.as_proposed`): the
  `default` stored with the photo is not what the screen shows.
- **`/admin` routes** (`api/admin/`, managers only, module active):
  `procedures.py` holds the use cases, `views.py` the read model (labels from
  the procedure's OWN catalogue version; "due in N working days" counted here
  on the plugin's calendar). The dashboard (`/inbox`) keeps a finished
  procedure for 30 days; `GET /admin/dossiers` lists them all, newest first,
  paginated (the front's "Toutes les démarches"). After `frozen_at` a
  procedure takes no change and no new version of a piece it was sent with (a
  RECEIVED piece still arrives).
  A response's `dry_run` writes nothing. A deferred change moves (the row, not
  a copy: UNIQUE(source_event_id, procedure_code)) into the family's next
  draft when this one is sent or cancelled. Generation (outside `/admin`)
  takes a piece that is MISSING, STALE or READY and not frozen, and a landed
  render makes it READY (`engine.filing.piece_rendered`). The routes taking a
  file (`…/versions`, `…/send`, `…/correspondence`) get the upload body cap in
  `core/middleware/request_limits.py`; a new one must be added there.
- **Daily jobs** (`engine/jobs.py` decides, `worker/engine_jobs.py` runs, session
  advisory lock `0x0AD3_0004` on a connection of its own: a session hands its
  connection back at each commit). Communities: the CRM's active subscriptions
  plus local periods still open (reconciling closes them); module off or no
  plugin = nothing, no notification. Per community: baseline + calendar
  procedures (once per family and `period_key` year, only between
  `opens_annually` and the annual due date) committed LOCAL first (journaled);
  then the deadline pass and its in-app notifications CRM first (deadline rows
  only, no deferred check): one per rung of the reminder ladder J-14, J-7, J-2
  (`deadline.reminders_sent`, `DEADLINE_REMINDER_RUNGS`), one when missed. The
  email is NOT per deadline: it is the summary (`admin_digest.summary`), OFF
  unless a community's admin turned it on (`digest_setting`, one row per
  community; `api/admin/digest.py`, GET for managers, PUT for admins, 2398).
  The admin picks the rhythm (`DigestCadence`: working days, weekly, every two
  weeks from `first_on`, monthly first weekday) and the recipients, admins or
  managers. Once every community is done, `worker/digest.py` handles each
  community whose scheduled date has come since `last_due_on`
  (`engine/digest_schedule.py`, pure, shared with the API's « Prochain envoi »;
  no date whose run came before `enabled_at`, which moves when it is turned on
  or its rhythm changes). Its period is `[period_from, now of the build)`, NOT
  the run's `now`: what this run recorded (missed, late, in force) is stamped
  after it. News READ from the database: `status_event` to IN_FORCE with
  `reason: effect_date` or `manual: true` (not the baseline's), inbound
  `correspondence` and attached mails to qualify, MISSED by `resolved_at`,
  third parties late by `reminded_at`; plus overdue, and upcoming up to the
  next summary (at least 14 days). Nothing to tell: skipped, the period still
  moves on. Recipients still admin/manager, minus an `admin_digest` email OFF
  in their profile. ONE email per recipient per day across the communities due
  (criterion 4.1; `dedupe_key` = user + day); CRM committed first, then the
  setting (a lost local commit re-sends the same message, deduped). A procedure in force tells
  its managers and the members whose meter it made active, an answer recorded
  tells the other managers (`shared/procedure_notifications.py`, in-app; used
  by the worker AND the API). A community's past-due deadline goes MISSED but stays
  UNRESOLVED (`lifecycle.UNRESOLVED`: still overdue on the dashboard, still met
  late, superseded by a new clock); a third party's stays OPEN and is told once
  (`reminded_at`, in-app only); a finished procedure's closes CANCELLED
  silently; EFFECT dates are the effect job's (below). Opening a
  calendar procedure cancels the converted July deadline it takes over (open,
  on a MIGRATION dossier, unlinked, same code/party/kind, and no rule of that
  code in its own procedure). Nothing after the commits may read ORM
  state: a rollback expires it, and async lazy loads raise `MissingGreenlet`.
- Holidays are data: `engine/calendar.py` raises `CalendarNotCoveredError`
  past the file's years instead of assuming none. workalendar is a TEST
  dependency only: the independent oracle the plugins' calendar files are
  checked against.

## Effects: the core's regulatory badges (phase 3)
- `engine/effects.py` keeps the core's `regulatory_link_status` in step with
  the procedures: it loads the changes, pins the row each owns or moves
  (`payload_json["episode"]`, once; a deferral moves the change, never the
  row), and writes what differs. **One row per stay**: an addition OWNS a row
  keyed by the procedure where it was first filed (the baseline's for one the
  baseline filed) and its number there (`episode_no`, `no` in the pin, absent:
  1); a procedure in force before this engine keeps its single row, a key is
  always 1. A number is never given again, but an entry taken back in its draft
  and announced again there keeps its own (`steps.announced_as`). A removal pins the row of what it removes, never that of an
  addition filed after it (`_answering`; the baseline's own records excepted:
  `_photo_record`). A key taking effect ends the previous one (`_key_state`).
- **A meter's rows are decided in ONE place, `engine/timeline.py`** (pure,
  its docstring is the rule). Its moves, in the order the CRM announced them,
  each act from max(effect date, own day) (`effect_day`, option A); on a day
  the latest of those acting rules, and a take-back strikes its step out: the
  meter is where the moves left put it, so taking back a step that had changed
  nothing moves nothing. A row shows its stay: in progress or next, else to
  come, else over (ended), else withdrawn or refused. Do not
  add a case to `effects.py` for a row that reads wrong: fix the rule there,
  and let `tests/engine/test_timeline.py` say what else it changes.
  - A stay is written ACTIVE before it reads leaving or ended while a CRM
    record of its days still waits (the CRM aligns `meter_data` on that write
    only), up to its planned last day, then the plan runs again in the same
    `sync`. So is a stay over before anybody saw it (the job down, a late
    signature). One write aligns one RUN of records, without a day out between
    them (`Days.since`): where the stay goes on over a comeback the CRM still has
    (excluded or refused with its exit, or both dated later by the GRD), that
    record takes a write of its own, never before the annexe knows the comeback.
    One that files nothing (the GRD has the meter) is known by its day, kept on
    the meter's last step (`goes_on_over`, `routing._goes_on_over`).
  - One row per day: beside another tracked row (2-5) of the meter, a row to
    come carries its planned days, whatever its status; alone, none. The
    core's EXCLUDE reads "no dates" as every day. Unsigned once those days
    have begun, it steps aside (LEAVING, no first day) for the row in force.
  - WITHDRAWN has no dates: a dated one hides, for `latestBySubject`, the row
    that holds the meter.
  - ONLY changes this engine put in force follow it (`effect_day`); a row of
    before moves only when a later move ends its stay, or no longer does; one
    written from a comeback's day reads its own again (`effects._first_day`).
- `sync` and `go_in_force` plan again after an ACTIVE write. Only `sync` sets
  aside the meters the core refuses (`effect_error_json.subjects`) and writes
  the rest: `go_in_force` writes all of a procedure or nothing.
  A change whose day comes after its procedure went in force is written by the
  daily job on that day (`late_effect`, `late_written`, `settle_late`,
  `tracked_dossiers`). `_written_ahead` keeps what an in-force write put in
  the core while its step is not taken yet.
- A member is told of an ARRIVAL (`timeline.arrival`), once, on its day and
  after every effect of that day: never a first day corrected, a sent exit
  taken back (unless the entry it restores never brought the meter in), or the
  second entry of one day (`told_active`, on the change told, committed with
  the notice's caller). A stay already over is told all the same, late, with
  its own first day.
- **What the worker audits when it files an event is staged with the change**
  (`shared/audit_outbox.py`, table `audit_outbox`, migration 0008): two actions,
  `change.deferral_carried` and `change.deferral_lost`, written in the change's own
  transaction, sent to the core after every event, when the worker starts and
  by the daily job, once (`audit_log.idempotency_key`). Every other audit line of
  the annexe is still written after its commit, and a crash in between loses it.
- The plugin only maps its "sent" steps (`RegulatorPlugin.episode_status`);
  `build_registry` refuses one left unmapped.
- **Badges are a consequence**: `effects.sync()` runs AFTER the caller's local
  commit (worker routing; API defer, exclude, send, respond, transition,
  refile) and never fails the action; a refusal (one EAN in two operations) or
  a down core stays on the procedure (`effect_error_json`, kind "sync").
- **In force is core first**: `effects.go_in_force()` (pins committed, then
  the core and its audit row, then the step with `effects_written=True`).
  `move_to_step` refuses IN_FORCE with a tracked change otherwise
  (`EffectsNotWrittenError`), and entering a step settles the changes
  (refused, excluded when cancelled, applied in force). The daily job applies
  the effect dates that have come, then re-syncs every procedure that may
  still move, those refused, lapsed or cancelled within three days (a crash
  before their sync left the badge as it was) and those that keep a comeback's
  day (`goes_on_over`); a blocked effect keeps `effect_error_json` kind
  "in_force" and is retried the next day. `python -m worker.engine_jobs` runs
  the day now.
- The effect date is the EFFECT deadline (`lifecycle.start_rules`), never
  before `requested_effective_date`, and lands in `dossier.effective_date`.
- After a refusal (or a lapse) the detail offers `refusal`; `POST
  /admin/dossiers/{id}/refile` files the refused changes again as NEW changes
  (`source_event_id` NULL, `refiled_from`) into the family's open draft.
- `valid_to` is the last day in the operation (like `meter_data.end_date`).
- **One status per meter** (2026-11-01): the CRM shows the procedure's status
  in place of its own, and its own follows. An episode written ACTIVE turns
  the meter's waiting `meter_data` rows of that stay (up to the first day out)
  ACTIVE from `valid_from` — a crm-backend trigger
  (`align_meter_data_on_activation`,
  SECURITY DEFINER; mirrored in `tests/sql/crm_test_schema.sql`), not this
  service, which still cannot write `meter_data`. crm-backend refuses a hand
  status change while the procedure drives it (409).

## The reception address (phase 4)
- One mailbox serves every community; each community's address is
  `INBOUND_ADDRESS_TEMPLATE` with its random code (`inbound_address.token`,
  one live per community, an admin rotates it). The worker polls the mailbox
  by IMAP (`worker/inbound.py`, `ports/inbound_mailbox.py`, stdlib `imaplib`
  in a thread; off without a template or host): no inbound route anywhere
  (IMAP chosen over Brevo's inbound webhook, 01/11/2026).
- Per mail: parse (`domain/inbound_mail.py`, stdlib `email`), the community
  from the code in a recipient header (To, Cc, Delivered-To, X-Original-To…),
  dropped when unknown, revoked or the module is off; once per (community,
  sha256); the raw .eml and each attachment stored content-addressed; the
  procedure by `[OPT-<id>]` (subject first, then body; the community's own
  only, the id is global) else an `external_ref` it mentions; the plugin's
  `suggest_response` kept only when the procedure offers it from its step;
  managers told in-app (`admin_correspondence.received`). A mail is marked
  seen after it is stored or dropped; a storage or database failure leaves it
  unseen for the next pass.
- Nothing moves a procedure on its own: a manager qualifies a mail (« Ajouter
  une réponse » with `inbound_mail_id`: its .eml becomes the correspondence's
  file) or attaches/discards an unmatched one, and may make an attachment a
  piece's version (`…/versions/from-inbound`). `inbound_mail.status` is a
  working state; the files and `inbound_mail_attachment` are evidence
  (append-only).

## Triggers and completions (phase 4)
- **Where a change goes** is `engine.filing.placements`, used by the router
  AND the baseline. A community change feeds an operation procedure once per
  operation holding meters (`EngineCrmRead.operations_in_use`; a new
  representative is a PARTAGE_MODIF per operation plus a CE_ACTUALISATION),
  hence the change index `uq_change_source_operation` (source event,
  procedure, `COALESCE(id_sharing_operation, 0)`; migration 0006). A
  definition's `absorbs_change_kinds` takes those changes of an operation
  instead of their handlers while it has an OPEN draft there (PARTAGE_AUTORISATION
  v2: a new operation's first meters, key, representative go into its
  request; once sent, the next ones are a PARTAGE_MODIF). `operation_deleted`
  is `UNDO_ONLY`: it compensates the `operation_created` a draft holds and
  files nothing otherwise.
- **CWaPE v2 files** (valid from 2026-11-01): PARTAGE_AUTORISATION
  (`operation_created`, absorbs, asked), CE_NOTIFICATION (`community_created`,
  asked), CE_ACTUALISATION (`representative_changed`, `statutes_changed`; the
  event type says statutes or ROI, which picks the piece), PARTAGE_FIN
  (`ends_operation`). The plugin reads `operation_kind` from the
  `operation_created` change's CRM type when the context does not say it.
- **Baseline asks** (`asked_at_baseline`, first activation only): one item per
  operation (operation procedure) or one for the community, keyed
  `ask:<CODE>:<op or 0>`, choices active (done; the default where a meter is
  active) / not_notified (its draft opens, first, so meters said not notified
  are absorbed) / in_progress (born sent; the operation's meters in progress
  join it, on its date). No episode for them; `asked()` makes an
  `operation.created` in flight ALREADY_REFLECTED. A community therefore
  always has a baseline to confirm (its creation's notification): API tests
  that want none use `tests/procedures.baseline_all_done`.
- **Ending an operation** (`ends_operation`): `effects.go_in_force` first
  cancels the operation's open drafts (excluding what they held deferred,
  reason `operation_ended`, and planning them with it), files a `meter_removed` (reason
  `operation_ended`) for every meter episode the core still holds there (2–6)
  that no live removal already takes out (a deferred one on a cancelled draft does not),
  then plans as usual (each ends the day before the effect date), and ends the
  active key with a direct write (no change carries a key's end). A later CRM
  removal of such a meter is ALREADY_REFLECTED (a removal already filed or in
  force, no addition since).
- **After a refusal or a lapse** the drafts are tidied (above): the exit of
  a refused entry goes (`addition_refused`), the corrective of a step that
  lapsed keeps its new day only; a system draft left empty is cancelled
  (`lifecycle.cancel_if_emptied`), ready or not.
- **The effect date by hand**: `POST /admin/dossiers/{id}/effective-date`
  (2397 unless an EFFECT deadline is OPEN) moves the deadline and
  `dossier.effective_date`, keeps the correction in
  `metadata_json["effective_date_corrections"]` (thread kind
  `effective_date`), audits `dossier.updated`; the daily job applies it.
- **Pre-fill**: one operation's participants include its waiting meters (3, 4);
  community-wide lists keep the active ones. `representative_name` comes from
  the CRM's representative where the form has the field.

## Signing a piece in the app (signature annexe, 2026-11-03)
- A per-member COLLECTED piece whose current version is TO_SIGN can be signed
  in the app when its plugin says where (`RegulatorPlugin.signature_layout(code)`
  -> `SignatureLayout`: the PDF's own signature field and the form fields the
  signer fills; CWaPE: annexe 8, `Champ de signature 1`, « Fait à » 21
  required, « le » 22). The fake plugin has `member_declaration`.
- `POST /admin/dossiers/{id}/documents/{doc}/signature-request` (manager, 202)
  needs the community's `signature` module (2600), a signable piece (2601), an
  account linked to the member (2602) and no live request (2603). It commits a
  `piece_signature` row (status REQUESTED), THEN publishes
  `signature.request.create`; a broker that refuses turns the row FAILED and
  answers 503 (2604), so the piece stays askable. Idempotency key
  `admin-doc-{piece}-v{n}-{attempt}`: a declined or expired request is followed
  by a new attempt, never a reused key.
- `worker/signature_events.py` binds the durable
  `worker-administrative-document-signature` to the signature service's
  `SIGNATURE_EVENTS` (`signature.event.administrative_document.>`, declared by
  that service, never here). Events are correlated by OUR idempotency key only.
  `completed` downloads the sealed PDF, checks its sha256, stores it under our
  own content-addressed key as a FINAL version (`generated_by = "signature"`)
  and runs `supply_piece` with SIGNED, as an upload would; on a procedure
  already sent it only records the request signed (`signed_after_sending`).
  The evidence stays with the signature service (`evidence_*_key` on the row).
- `piece_signature` (migration 0006, unreleased) is a working state, not
  evidence: one live row per piece (`uq_piece_signature_live`).

## Two DB-enforced invariants
- **The journal writes the status.** `status_event` is append-only, and
  appending a row COPIES its `(to_status, to_step)` onto the subject
  (`propagate_journal_head`). A direct write of `status`/`step` is refused on
  the spot (`forbid_direct_status_write`, trigger depth 1), and a DEFERRED
  constraint trigger rejects at COMMIT a subject born with a status nobody
  journaled. So: never assign `.status`/`.step` on a model — append the event,
  flush, `refresh(subject, ["status"])`. Several changes per transaction are
  fine (the deferred check reads the final row).
- **Two levels of status.** `dossier.status` is the engine's common
  `ProcedureStatus` (draft, ready, sent, in force, refused, cancelled, lapsed);
  `dossier.step` is the regulator plugin's string, validated by the plugin. No
  regulator code is ever a DB enum. July codes 3/4 (dossier) and 1/3/4
  (document) are retired; they survive only in the journal's history.
- **A version is evidence.** `document_version` and `correspondence` are
  append-only; `file_ref` is content-addressed. There is no update path; never
  add one.
- **A sent piece is final** (migration 0005, `tests/test_db_final_pieces.py`).
  Once its procedure is frozen, a piece takes no new version (a RECEIVED piece
  excepted), is never deleted (nor is its procedure: `trg_dossier_sent_guard`,
  since a cascade reaches the piece after the procedure row is gone), and
  changes nothing but its journaled status. A version's `stage` (draft, final,
  to sign) and `watermark` agree by CHECK. A template a version or a render in
  flight used keeps its bundle (file_ref, version, region, doc_type, format,
  scope) and is never deleted; `valid_to` and `label` stay editable. The
  released bundle bytes are pinned by `tests/test_released_bundles.py`: a
  revised form is a new `v<n>` folder plus a new row, and the lock gains it.
- **A CHECK that evaluates to NULL passes.** `kind IN (1, 2)` on a NULL kind
  lets the row through. The multi-branch CHECKs are wrapped in
  `COALESCE(…, FALSE)`; keep doing that.

## Generation
- Three steps: `GET /prefill` (CRM → payload, persists nothing) → `POST /generate`
  (freeze the snapshot, claim the slot, commit, publish) → `GET /render-status` (poll).
- **`document_render` is the in-flight slot**, not columns on `document`.
  `UNIQUE (id_document)` makes "one render at a time" an `INSERT … ON CONFLICT DO
  NOTHING` (rowcount 0 → 409). Success DELETEs the row; the version is the record.
- **Never journal a render.** It is a technical retry, not a regulatory
  transition — a `status_event` for it would become the journal head and break
  every later status write. The piece it completes is journaled instead
  (READY, by `engine.filing.piece_rendered`).
- **The snapshot is captured at REQUEST time.** `GenerationResult` is
  `extra="forbid"` and echoes only `metadata`, never `data`, so re-reading the
  CRM when the result lands would defeat the whole point (spec R2).
- **Correlate results by `docgen_request_id`, never by `metadata`** — metadata is
  data that round-tripped through another service. Tenancy comes from the row,
  which forces `_find_render_unscoped` to be the one unscoped read in the service.
- **Drafts, finals, to sign** (phase 2). A generated piece renders as a DRAFT
  stamped with `plugin.draft_watermark` (and `-brouillon` in its file name); a
  collected one as TO_SIGN, unstamped, and stays MISSING until the signed upload
  (FINAL, SIGNED). `POST /admin/dossiers/{id}/finalize` renders each reviewed
  draft again from ITS OWN snapshot and template, unstamped; sending (and any
  step change into SENT) refuses with 2385 while a supplied piece's current
  version is not FINAL or a render is in flight. An upload is always FINAL.
  The result handler refuses a draft whose result does not echo the watermark
  (an older docgen ignores unknown options) and drops a result for a sent
  procedure.
- **Pre-fill** (`domain/prefill.build_snapshot`): a per-member annex 8 is that
  participant's (identity, their own EANs only); every AcroForm field is seeded,
  in the form's order, a checkbox as False (`ACROFORM_FIELDS`, kept in step with
  the manifests and PDFs by `tests/test_template_bundles.py`); the DSO
  conventions take the procedure's DSO, requested date and key; the key
  description reads the operation's latest approved key
  (`get_operation_key`). `key_description` is the one bundle that is OptimCE's
  own layout (jinja-html), not a regulator file. Its `part` is a percentage or a
  word: a consumer's -1 (`PRORATA_SHARE`) is « Dynamique au prorata », never a
  number, and an iteration's part is its share of the injection still available
  (`_injection_shares`, mirrors crm-backend's `keys/conformity/shares.ts`), not
  the part of the whole the CRM stores. v1 formats every part as a number, so a
  piece not sent yet was moved to v2 (migration 0007).
- **A piece keeps its template**: pinned at birth (`engine/templates.py`,
  `sync_pieces`) or at first render; `upgrade_template` re-pins explicitly.
- **One click** (`POST /admin/dossiers/{id}/regenerate`): a fresh pre-fill plus
  the reviewer's own edits, i.e. what the current version's snapshot holds and
  its `prefill_json` did not (`domain/prefill.carry_over`). No `prefill_json`
  (an upload, an older render) answers `needs_review`.
- **What the detail says of a piece**: its current version (stage, sha256,
  generated or not), the render holding its slot (rebuilt from the server, so
  it survives a reload), the last check of its current version, the template
  it renders with from the REGISTRY (pinned or in force, `template_superseded`)
  and a per-member piece's participant; the procedure says `finals_ready` and
  `has_entry_sheet`.
- **Fiche de saisie** (`GET /admin/dossiers/{id}/entry-sheet`): a plugin's
  `entry_sheets/<piece>.yaml` (`engine/entry_sheets.py`, contract
  `entry_sheet(code)`), filled from the piece's current version. CWaPE has the
  two community forms; `tests/regulators/cwape/test_entry_sheets.py` keeps each
  key one its bundle binds.
- **Finals archive** (`GET /admin/dossiers/{id}/finals.zip`, binary, so KrakenD
  no-op): every supplied piece's final, named `NN-<file>[-<member>]`, each
  checked against its sha256 on the way out (2390 when the stored bytes
  changed), plus `SHA256SUMS.txt`; a deterministic zip. 409 (2385) while a
  piece is a draft or rendering.
- **Verify** (`…/versions/{vid}/verify`, criterion 2.1): the render slot with
  `purpose=VERIFY` re-sends exactly what the version froze; the result lands in
  `version_check` (identical, different with the renderer, failed), never as a
  version. Allowed on a sent procedure.
- `origin` describes how the CURRENT version was produced, so both the upload and
  the render path set it.

## Conventions
- Tenant column is `id_community`; scope every owned-DB SELECT with
  `with_community_scope`. `with_community_scope` types SELECTs only — a DELETE
  needs the predicate by hand.
- **The template registry is two-tier, and reads and writes scope differently.**
  `document_template` uses `id_community IS NULL` for a platform default, so it
  can't use `with_community_scope`. (Deadline rules are the catalogue's only,
  never overridden.) Read through
  `_visible_row` (own override OR default), write through `_own_row` (own
  override only). `Role.ADMIN` is community-scoped, so a getter feeding a PATCH
  that accepts a default would let any community edit the CWaPE registry for
  every tenant.
- Cross-DB refs (`id_sharing_operation`, `id_member`, `ean`) are plain columns, never FKs.
- Errors: `ErrorException(errors.admin.X, status_code=...)`; every key needs all
  four locales (`tests/test_locales.py` enforces it). Generation block is 2360-2365.
- CRM `address.number` is a **VARCHAR(32)** since 2026-08-30 (`12A` is a real
  Belgian house number). The port still coerces via `_as_optional_str`, which is
  now a no-op — keep it, so the port survives either column type.

## Gotchas
- **`api/administrative_document/routes.py` must NOT `from __future__ import
  annotations`.** `with_default_error` resolves string annotations against its own
  module globals, so stringified Pydantic body types get demoted to query params
  (FastAPI 422 `loc:[query,body]`).
- **`streams.json` order is load-bearing** and JSON cannot say so:
  `ADMIN_DOCUMENT_EVENTS` must come first because it used to own
  `optimce.administrative_document.>` and has to give those subjects up before
  ADMIN_DOCUMENT / ADMIN_DOCUMENT_DLQ can claim theirs. JetStream rejects overlap.
- **`CREATE TABLE IF NOT EXISTS` never adds a column.** While unreleased,
  `schema.sql` IS the migration, so an added column also needs an idempotent
  `ALTER TABLE … ADD COLUMN IF NOT EXISTS` beside it — otherwise re-applying the
  file silently does nothing and it surfaces as an UndefinedColumnError at runtime.
- **Bundle edits need a version bump.** `document-generation` caches bundles on
  disk keyed by URI with no invalidation; re-uploading to the same versioned
  prefix has no effect until `up --force-recreate document-generation`.
- **Nothing under `tests/` may read outside the repo.** `domain/regions.py` falls
  back to the monorepo's shared `reference/regulators.json` (`parents[2]`), which
  does not exist in the standalone checkout CI builds — so the suite vendors a
  copy at `tests/fixtures/regulators.json` and `conftest.py` exports
  `REGULATORS_CONFIG_PATH` to it. Skipping that made 128 tests pass on a dev
  machine and fail in CI, all as one swallowed 2303. `tests/domain/test_regions.py`
  keeps the copy honest against the shared file when it IS checked out.
- CWaPE workbooks enforce data-validation dropdowns, so a label that is not
  character-for-character right shows as a validation error. `cwape_labels.py`
  holds them and `tests/test_template_bundles.py` re-reads the shipped workbooks
  to prove they still agree.

## Verify
`cd administrative-document` then: `ENV=test DOCKER_CONTEXT=desktop-linux
.venv/Scripts/python.exe -m pytest -q` (needs Docker Postgres on 5433) ·
`.venv/Scripts/python.exe -m ruff check .` · `... -m ruff format --check .` ·
`... -m mypy .` (what CI runs: tests included).

In several processes, each on a database of its own (same Postgres, started
and removed by the command): `.venv/Scripts/python.exe -m tests.parallel -n 6
[pytest arguments]`; `--out <folder>` keeps each process's report. The whole
matrix, two and a half to four hours that way:
`MATRIX=full MATRIX_LOG=matrix.tsv .venv/Scripts/python.exe -m tests.parallel
-n 6 tests/engine/test_correction_matrix.py` (one line per shape, "ok" or its
faults). `MATRIX_ONLY=<text>` keeps the shapes whose name contains it, or, given
the log of an earlier run, those that did not pass; `MATRIX_TRACE=1` with
`-s` prints the rows at each act, `MATRIX_DEBUG=1` the changes. `MATRIX=full` also
plays every sequence of `test_timeline_days.py` (no database).
