# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Initial release. Tracks the regulatory dossiers an energy community must
  produce, submit and follow up — creation notification, annual reporting,
  energy-sharing authorisations, modifications — and generates the mandated
  forms.
- **A journaled state machine.** Documents move `draft → ready → sent →
  acknowledged` (plus `obsolete`); dossiers move `in_preparation → submitted →
  complete → closed` (plus `lapsed`). A status is never edited in place: every
  change appends an immutable `status_event`, and a DEFERRED constraint trigger
  rejects any `status` not backed by a journal row. A correction is a new traced
  transition; history is never rewritten.
- **Immutable versions.** `document_version` is append-only with a
  content-addressed `file_ref` and no update path, so what was transmitted can
  always be retrieved exactly as it was sent.
- **Derived deadlines.** `deadline_rule` rows make regulatory clocks
  configuration rather than code: a transition evaluates the matching rules and
  materialises the deadlines. Business-day arithmetic respects Belgian public
  holidays, including the movable feasts. A daily sweep at 06:00 Europe/Brussels
  raises upcoming and missed deadlines.
- **Generation of the mandated CWaPE forms.** `GET /documents/{id}/prefill`
  builds the payload from the CRM and persists nothing; `POST
  /documents/{id}/generate` freezes the snapshot, claims the render slot, commits
  and publishes; `GET /documents/{id}/render-status` polls. Rendering happens in
  the platform's `document-generation` service over NATS. `document_render` is
  the in-flight slot and its `UNIQUE (id_document)` makes "one render at a time"
  an `INSERT … ON CONFLICT DO NOTHING` — a second concurrent request gets a 409.
  Results correlate by `docgen_request_id`, never by round-tripped metadata.
- **Eleven registered template bundles** wrapping the regulator's own forms — six
  fillable PDFs (AcroForm), three XLSX workbooks and two DOCX conventions — each
  with a manifest declaring the field bindings, the repeating-block anchors and
  the form's real row capacity.
- **Two-tier template and deadline-rule registries.** `id_community IS NULL` is a
  platform default and a community row is an override; reads resolve to either,
  writes only ever touch the community's own row.
- Region resolution from the shared `reference/regulators.json`, so an unknown or
  inactive regulator fails loudly instead of silently falling back to Wallonia.
- A member-facing `GET /filings/mine`, a cross-dossier `GET /deadlines`
  dashboard, and a per-dossier timeline over the status journal.
- Notifications for `admin_deadline.due_soon` (informational),
  `admin_deadline.missed` and `admin_dossier.acknowledged` (transactional).
- Two deployables from one codebase: the FastAPI API (`main:app`) and a NATS
  worker (`worker.main`) that runs the generation and result consumers plus the
  deadline scheduler.
- API error messages in English, French, Dutch and German, selected from the
  request's `Accept-Language`.

- `python -m worker.repair_stranded [--community ID] [--apply]`, in the
  worker container: the rows the engine left before the draft-removal fix
  (deferred changes stranded on a closed procedure, phantom removals beside a
  deferred addition), listed by a dry run and repaired with `--apply` through
  the engine's own paths, then synced to the CRM. A deferred entry the old code
  dropped while it was moved to a later day is kept, on the day the CRM has.
  Idempotent; takes the daily jobs' lock. A phantom pair followed by a later
  change of the same meter is left to a person, like a stranded row.
- **A meter the grid operator already authorises** (`operation.meter_added` with
  `already_authorised`, `engine/known_entry.py`) opens no draft: it is recorded in force on
  its own day, past or not, in a starting-state procedure of its own, and the CRM reads it
  active from that day. No member is told. With a `correction_id`, the day of the entry in
  force moves instead. A meter whose entry or exit is under way there is filed as usual,
  and one on a starting state still to confirm is covered by it. No schema change. Ship
  before or with the crm-backend that sends the flag.
- `python -m tests.parallel -n <processes> [pytest arguments]`: the tests in several
  processes, each on a database of its own, for the runs nobody waits for in one
  (`MATRIX=full`).

### Changed

- **One badge row per stay.** Each entry of a meter in a procedure owns a row of the CRM's
  `regulatory_link_status` (`episode_no`): a stay that is over keeps its days when the
  meter comes back in the same procedure. Needs crm-backend's
  `2026-12-24_regulatory_episode_no.sql` first, with the annexe stopped: a version older
  than this one cannot write badges once the unique key has four columns.
- **A correction is told to the CRM once**, at its last event (`correction_last`). In
  between, the meter stood where nobody had put it: the CRM's own records could turn active
  before their day. From a crm-backend that does not send the field, after each event as
  before.
- **A draft holds only what changes something for the grid operator** (`engine/tidying.py`).
  The exit of a meter whose entry was refused, the comeback of one whose exit lapsed, the
  take-back of a step that never counted are excluded by themselves once a correction is
  complete, and after a refusal, a lapse, an exclusion or a sending; the audit of the
  action names them. Notified, the last kind could bring in a meter nobody wants there. A
  step the operator keeps for that reason is taken back the day it would count again.

### Fixed

- **The audit of a deferral carried, or lost, survives a crash.** The two lines
  (`change.deferral_carried`, `change.deferral_lost`) are written with the change they
  describe, in the annexe's own database (`audit_outbox`, migration 0008), then in the CRM,
  once (`audit_log.idempotency_key`, crm-backend's
  `2026-12-24_audit_log_idempotency_key.sql`): right after, with the next event, when the
  worker starts or by the daily job. The annexe's other audit lines are still written after
  their commit, and a crash in between still loses them.
- A worker that dies after filing an event and before telling the CRM tells it when the
  event comes back (`processed_event.to_sync`, migration 0008): the badges waited for the
  daily job.
- Deferring or excluding a change refreshes the screens of every procedure in which another
  step went along, not only the one acted on.
- A step refused, lapsed or cancelled for itself stays out when the CRM moves an entry a
  manager had excluded before it in the same draft: it came back in a draft by itself.
- A step corrected again after a corrective that never reached the grid operator (excluded,
  cancelled, refused, lapsed) is read against what the operator has: it was skipped as
  already filed, or filed beside the old one.
- An answer that crosses a corrective already sent: after a refusal or a lapse, the step the
  grid operator keeps is taken back if a later corrective went out meanwhile, tells nothing
  if the CRM is back on its day, and keeps its place in the meter's days. The badge read
  out, or in without its last day.
- Filing a refused procedure again judges each step on its own day, and files the two halves
  of a corrected step together: « Corriger et renvoyer » always answered 409 for a refused
  corrective. A step the CRM has moved or deleted since is not filed again.
- A refused corrective no longer excludes the meter's real exit, and an exit excluded
  because its entry was refused in another procedure is filed once that entry is moved.
- A stay that began and ended while the daily job was down is written active over its own
  days, then ended: the CRM's record of the meter follows, and the member is told, late, with
  the day it began.
- Where the grid operator was never told of an exit and its comeback, or dates both later,
  the CRM's record of the comeback becomes active too: the meter never left for the operator.
- A badge written ended just before a crash is no longer turned active again by the same
  morning's run, and writing a stay active no longer activates the records of a comeback
  still waiting for the grid operator.
- The badge of a procedure refused, lapsed or cancelled just before a crash is put right by
  the daily job.
- A ready draft that a correction empties is cancelled, like a draft not ready yet.
- A step a manager excluded stays excluded when the CRM corrects another step of the meter,
  and so does an exit refused with the corrective of its entry: the grid operator keeps that
  entry, on its first day.
- An entry moved twice before its corrective was sent, its exit sent too, was skipped the
  second time: the draft kept the meter's removal alone.
- **A meter whose entry has no day is tidied like any other.** What the baseline said of a
  meter, or filed for it, may have no date: the exit of such an entry, refused by the grid
  operator, stayed in its draft, and nothing useless was taken out of that meter's drafts.
- **A meter answered « not notified » keeps its entry when it gets an exit.** Such an entry
  has no date. An exit filed while it still waited in the draft cancelled it, even months
  away: the operator heard of neither. Both are told now, the entry first. The same for an
  entry refused, sent again, whose exit is then moved, and for an exit without a date and a
  later comeback. Deleting the meter still cancels it; so does moving or deleting its own
  record in the CRM.
- **The answer to the starting state comes to the same whenever it is given**: before what the
  CRM announces of the meter, after it, or in between. What the photo finds of a meter is now a
  step of that meter, on its day in the CRM, from the photo on (`engine/photo.py`), and the
  answer says what the operator has of it. Until now a manager who answered late could lose a
  comeback, or be left with it in another procedure than the entry before it, and the CRM
  could show it withdrawn. Nothing shows before the answer, as before. A procedure can still be
  marked as sent meanwhile: what was sent is not told again, and the meter is where it would
  have been. "In progress" is taken for a meter whose correction was sent already, and a member
  is told that a meter became active only once the answer says that it was not before.
- **A deleted meter does not come back.** Out already, its comeback sent to the operator, the
  meter was deleted: the exit that cancels the comeback could leave the draft as saying nothing
  new, when something else was excluded there. A comeback refused, or taken back since, needs no
  such exit.
- **« Not notified », after a correction the operator refused**, or several: the entry is told
  on the day the CRM has it, and an entry deleted since is not told at all. And a meter taken
  out on the very day its record starts was there: its entry and its exit are both told.
- **A correction the annexe never saw the end of** (the module was off, or an older CRM does not
  say which event is its last) no longer keeps the meter's badge from being written.
- **The first day of a stay that is over, corrected in the CRM.** The meter had left while the
  module was off, and the manager answered that the operator knew of its exit: the corrected
  entry was the last thing told, and the meter read active for good. The exit keeps its place
  after it, and the meter ends as it had.
- **The badges are right as soon as the starting state is answered**, no longer at the next
  daily run, and what the answer makes useless leaves the drafts at once.
- **The module turned off, then on again, before the starting state was answered**: the
  community's next events all failed. The same task goes on, on a photo taken again. What was
  filed about a meter meanwhile keeps the question open about that meter; one gone and back
  since is asked about as it is now. What went into force meanwhile (a meter, a key, a request)
  is not asked about, its exit planned or not: the CRM refused the whole answer over it, or the
  operator was told of the meter twice. A meter in force since that first question, and gone
  from the CRM while the module was off, is asked about as gone.
- **« Not notified » is proposed for a meter the CRM has and the operator was told is out**,
  when that question is asked again. « In force » was: confirmed unread, it dropped the
  comeback still waiting, and the operator kept the meter out. It goes by what the operator
  has when the page opens, or when a line is confirmed with no answer of its own: an exit sent
  since, or lapsed since, changes it. The answers and what each does are the same. An operator
  that has the meter back already: answer « in progress », with the day it was sent, and
  record its answer. Known limit, to be fixed apart: « in force » is not that answer there.
  The exit sent before is read after it: the meter reads leaving, then ended, and nothing is
  filed.
- **The module turned on again no longer asks about a meter whose exit is still to come**: said
  not notified, which was the default, a second entry was filed for it.
- **What the CRM changed while the module was off, of a step the annexe had planned, is told
  when the module comes back on**, as the CRM would have told it with the module on: the step
  taken back on its day, then on its new day if it has one. An exit or an entry still to come
  (in a draft, deferred or sent), or an exit already in force: in a draft its line goes, or
  moves to its new day; deferred, it stays deferred on its new day; sent or in force, a
  corrective draft holds its take-back and its new day; a deferred exit moved keeps its audit
  line « deferral carried ». Nothing is asked about that meter on the reactivation screen any
  more, unless the annexe never heard of its entry: then the question stays. Before, the old
  step stayed: an exit deleted or moved in the CRM reached the operator on its old day unless a
  manager left it out by hand, and one already sent was never taken back; an entry deleted or
  moved, or a key approved for a later day, was not told at all. The same goes for a starting
  state nobody answered before the module went off, for the steps still to come that the CRM
  deleted or moved to a day still to come: a day gone by, on either side, is the question's,
  and so is the answer it proposes. A meter deleted from
  the CRM altogether leaves on its planned day, or on the day the module came back if that is
  earlier: the day it was deleted went with its records. Only the meter's last step is read:
  when the CRM's records no longer say which of its stays that step belongs to, it is left as
  it is.
- **An exit announced on its own while the meter's exit is planned on another day** moves that
  exit to the new day, as a correction would. It was read as already known, and the operator
  kept the first day. A CRM that moves an exit takes it back first, so this came only from the
  module being off, or a CRM that does not.
- **A key planned in a draft is no longer replaced by a key for a later day**: both are told,
  the first applying until the second. Only a key from the same day on replaces it.
- **A first day corrected in the CRM before this version is installed**, the starting state
  still unanswered: the operator was told that the meter left. It is told of the correction, or
  of the new day alone when it had been told nothing. The next exit of a meter found gone, and
  back since, is filed.
- **« Corriger et renvoyer » no longer offers the take-back of a step the grid operator
  refused too**: the new day goes alone, and the old day is no longer offered. A corrective
  refused with the entry it answers is offered only once that entry is filed again.
- An entry moved before it was sent keeps its row in the CRM: each edit left one more
  withdrawn row, for it and for every entry after it.
- A meter moved between two operations: the CRM is told once both are corrected, also when
  an event is redelivered in between. An event replayed after the last one of its correction
  completes it again (`processed_event.ends_correction`, migration 0008).
- An exit moved in the CRM after the module was turned off and on again is filed on its new
  day.
- **An entry the grid operator has, moved, is told with its new day.** When an earlier entry
  of the same meter still waited in the draft, only the cancellation was filed: sent that
  way, the operator took out a meter the CRM has from the new day on. Moved again before it
  is sent, it still is.
- **An exit on the very day of an entry that was deleted is an exit.** The operator has the
  entry, its record is deleted, then the meter leaves on that day: the exit was read as the
  cancellation of that entry, or not filed at all (a comeback on the day of a deleted exit),
  and the badge stayed as before. Both are filed now, on the same day, also when a correction
  announces the exit, and when the operator never accepted the cancellation: it keeps the
  entry, is told the exit, and the badge ends the day before. Undone or moved, the exit goes
  and the cancellation with it; lapsed, the two are filed again together.

- A change to the worker's consumer settings (`ack_wait`, `max_deliver`) now
  reaches the existing JetStream consumers when the worker restarts. nats-py
  applies them only when it creates a durable, so until now a new value was
  silently ignored by every deployment that already had the consumer. The
  worker logs the old and new values.
- A meter that comes back into an operation is no longer skipped as "already
  filed" while its removal is what was last filed. Until now the draft kept
  removing a meter that stays, or notified the old date, when a scheduled
  change was moved in the CRM while its entry was deferred or already sent,
  while its exit was deferred, before the baseline was confirmed, or after the
  badge write to the CRM had failed. A removal already sent is followed by a
  new addition; a duplicate addition is still skipped.
- A change cancels its inverse still in a draft (deferred or not) only when it
  takes back the same move: the same effective date; on another date, only a
  deleted meter (`meter_deleted`). A meter leaving on one day and coming back
  on another, or entering then leaving later, is now notified both ways: the
  grid operator heard of neither before. The same holds when a record is
  deleted in the CRM and the steps after it are announced again. Undoing a
  deferred change leaves a ready draft ready.
- A deferred change moved in the CRM stays deferred, on its new date and with
  its original deferral, when the core's events carry the same
  `correction_id` (audit `administrative_document.change.deferral_carried`).
  From a core that sends none, it comes back attached and that is audited
  (`administrative_document.change.deferral_lost`). A meter added again by
  hand later inherits no deferral.
- A meter's comeback is no longer notified without the exit it answers: filed
  while that exit is deferred, it waits deferred beside it; deferring or
  excluding a change in a draft takes along the move that answers it (the
  comeback after an exit, the exit after an entry), a deferred pair moves on
  to the next draft together, and cancelling a draft excludes the answer the
  manager deferred alone instead of sending it on by itself.
- A correction of crm-backend that takes back several steps and announces the
  unchanged ones again files nothing new for those: the step stays as it was
  (sent, in force, or deferred), and the meter's badges follow the order of
  its last announcement. A step announced again is read as the step on its
  date, never as "the meter's latest change": an entry announced again after
  its exit's take-back was cancelled is no longer skipped as already filed,
  a deferral follows its own step (the same one, or the one moved) and never
  another, and an entry that takes back an exit sent earlier gets no "meter
  active" notice whatever was sent after it.
- A meter coming back while its exit waits in a modification draft goes into
  that draft, even when the operation's authorisation request opened since:
  the two drafts no longer tell the grid operator opposite things.
- Each meter change put in force from now on takes effect on its own day (the
  CRM's date), never before its procedure's effect date; a procedure already
  in force keeps the badges it has. The badges of a meter are read from one
  timeline (`engine/timeline.py`): its entries and exits in the order the CRM
  announced them, the latest one acting on a day saying where the meter is.
  - An entry and a later exit of one meter sent in one procedure no longer
    read "leaving" then "withdrawn": authorised, active from the entry's day to
    the day before the exit, then ended.
  - An exit filed before its entry took effect ends the meter on its day. It
    stayed "leaving" for good.
  - A stay is written active once, on its first day (or the next day the job
    runs), before it reads "leaving", even when its exit was prepared before
    that day: the CRM's own record of the meter follows.
  - A moved entry or exit already sent gets one corrective draft (its take-back
    and its new date): a moved entry's first row ends the day before the
    correction takes effect and the new one follows; a moved exit keeps the
    meter until the day before its new date (or the correction's effect date).
  - Two procedures of one meter under way at the same time no longer block each
    other, whatever their status (sent, at the regulator, authorised): beside
    another row of the same meter, a row still to come carries its own days.
    The CRM refused every badge write of the meter, so none of its procedures
    could go in force. The row in force stays the one shown until they are
    signed, even once the day they ask for has come.
  - A procedure holding two entries of one meter writes each stay active in its
    turn, on a row of its own, and each member is told.
- Taking back, or moving, a meter's entry the grid operator never heard of
  (excluded, refused, lapsed) no longer opens a draft removing a meter it never
  had; nor does its later exit when its procedure lapsed.
- The two halves of a corrected step (its take-back, and the step on its new
  day) are deferred, excluded and cancelled together. The take-back alone told
  the grid operator the meter leaves while it stays.
- An entry authorised for a later day reads "authorised" until then, with its
  last day once its exit is planned; it read "leaving". A withdrawn badge has
  no dates.
- A step moved in the CRM no longer takes the deferral of a later step of the
  same meter when its own was neither in a draft nor sent.
- A meter the CRM refuses (one EAN in two operations) no longer keeps the
  other meters of its procedure, nor the community's next known entries, from
  being written; the procedure's error names it.
- Writing the badges of a procedure, or confirming a baseline, takes a number
  of statements proportional to its meters, no longer to their square.
- Ending an operation excludes the changes deferred on the drafts it cancels,
  and ends every meter of the operation the day before its effect date: a
  deferred removal no longer counts as the meter already leaving, which left it
  "leaving" for good, and an entry and exit sent together end with the others.
  Their additions read "withdrawn" at once.
- A member is told a meter is active once, the day it comes into the operation:
  an entry dated after its effect date on that day; never for a start date
  corrected, an exit already sent and taken back, nor twice when one procedure
  holds two entries of the meter or when an entry and its correction take effect
  the same day; not at all when both cancel out that day.
- A "not notified" or "in progress" baseline answer that files a meter's entry
  after its removal was sent keeps its badge row: the removal no longer moves
  it, also once that entry is in force.
- An operation's end retried after the CRM refused it still withdraws the
  additions of the drafts its first attempt cancelled.
- Confirming a baseline "active" for a meter whose removal went in force
  meanwhile writes it ended on the removal's last day (leaving when the removal
  is only sent), not active, and no longer collides with its comeback, sent or
  in force; that comeback is filed even before the confirmation.
- A draft on which a deferred change still waits is no longer cancelled when
  its other changes are excluded, undone by their inverse, or removals of a
  meter the regulator refused: the deferred change stayed on the cancelled
  draft and was never notified. A deferred change stranded so no longer makes
  the routing skip the meter's next event (it counts only while its draft is
  open); `python -m worker.repair_stranded` repairs the rows (below).
- A removal sent before the CRM had a badge row for the meter no longer takes
  the row of the meter coming back: that row read "leaving", and never became
  active once both went in force.

- The key description no longer prints « -100 % » for a consumer served pro
  rata, the CRM's code for it: it says « Dynamique au prorata », the word of the
  CWaPE's sharing forms and of the app. An iteration now shows the share of the
  injection still available that it hands out, as the app does (a key that
  hands out everything at each iteration read 100 / 0 / 0 %, it reads
  100 / 100 / 100 %), and the column says so. A total the CRM takes for 100 %
  (within 0.1 %) no longer raises the "total is not 100 %" warning. The layout is
  a new version, `key_description/v2`, which also prints a figure the reviewer
  typed (version 1 failed on it); a one-click regeneration keeps that figure
  instead of listing the iteration twice. Migration 0007 brings it into force
  and moves the pieces not sent yet to it: upload the bundle, then apply it
  before the new API image. A draft rendered before keeps its figures, and so
  would its final: regenerate it.

### Notes

- Two PostgreSQL databases are used: the CRM database, read-only, as the source
  for communities, members, meters and subscriptions; and a local database owning
  the dossiers, documents, versions, status journal and deadlines. Cross-database
  references are plain columns, never foreign keys.
- `scripts/sql/schema.sql` is both the schema and the migration — there is no
  Alembic. While the project is unreleased, adding a column also requires an
  idempotent `ALTER TABLE … ADD COLUMN IF NOT EXISTS` beside the `CREATE TABLE`,
  because `CREATE TABLE IF NOT EXISTS` never adds one.
- The CWaPE form files under `document-templates/` are the regulator's own
  documents, redistributed unmodified. They are not covered by this repository's
  Apache-2.0 licence — see [NOTICE](NOTICE).
