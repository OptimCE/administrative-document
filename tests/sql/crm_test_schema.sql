-- Test-only DDL for the CRM tables this service reads, plus the two it appends
-- to (audit_log and notification).
--
-- The real CRM schema is owned by crm-backend. This service SELECTs from it
-- (see ports/crm_core_sqlalchemy.py) and INSERTs audit and notification rows;
-- scripts/sql/schema.sql declares the LOCAL (owned) tables only. Tests run
-- against a single Postgres instance, so we mirror the minimum CRM DDL the
-- suite needs here.
--
-- Keep column types identical to production. `address.number` is a VARCHAR(32)
-- in the real CRM as of 2026-08-30 (a Belgian house number is `12A`, not 12);
-- the port still coerces with `_as_optional_str`, which is now a no-op rather
-- than a conversion, and is kept so the port survives either column type.

-- ---- community -------------------------------------------------------------
-- Mirrors core/database/models.py::Community plus the legal/regulatory columns
-- ports/crm_core_sqlalchemy.py reads. `regulator` is the coded field that
-- resolves to a Region (BE-WAL-CWAPE -> WAL); see reference/regulators.json.
CREATE TABLE IF NOT EXISTS community (
    id                       INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name                     VARCHAR(255) NOT NULL UNIQUE,
    auth_community_id        VARCHAR(255) NOT NULL UNIQUE,
    regulator                VARCHAR(32)  NOT NULL DEFAULT 'BE-WAL-CWAPE',
    vat_number               VARCHAR(32),
    legal_name               VARCHAR(255),
    iban                     VARCHAR(34),
    account_holder_name      VARCHAR(255),
    -- crm-backend 2026-11-01_community_representative_documents.sql (phase 4).
    representative_first_name VARCHAR(255),
    representative_last_name  VARCHAR(255),
    representative_email      VARCHAR(255),
    statutes_date             DATE,
    internal_rules_date       DATE,
    headquarters_address_id  INTEGER,
    created_at               TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at               TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ---- community_subscription -------------------------------------------------
-- Mirrors core/database/models.py::CommunitySubscription — the per-annexe
-- feature gate checked by require_feature().
CREATE TABLE IF NOT EXISTS community_subscription (
    id           INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_community INTEGER     NOT NULL,
    feature      VARCHAR(64) NOT NULL,
    is_active    BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_community_subscription_community_feature
        UNIQUE (id_community, feature)
);

CREATE INDEX IF NOT EXISTS idx_community_subscription_id_community
    ON community_subscription (id_community);

-- ---- address ----------------------------------------------------------------
-- Joined from community.headquarters_address_id for the dossier's legal header.
CREATE TABLE IF NOT EXISTS address (
    id           INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    street       VARCHAR(255),
    number       VARCHAR(32),  -- matches the real CRM: text, because 12A is a real house number
    postcode     VARCHAR(16),
    supplement   VARCHAR(255),
    city         VARCHAR(255),
    country      CHAR(2) NOT NULL DEFAULT 'BE',
    id_community INTEGER,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ---- sharing_operation ------------------------------------------------------
-- Every dossier is filed for one of these. The service reads it (scoped by
-- id_community) to validate what a dossier may be attached to.
CREATE TABLE IF NOT EXISTS sharing_operation (
    id           INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name         VARCHAR(255) NOT NULL,
    type         INTEGER,
    is_public    BOOLEAN NOT NULL DEFAULT FALSE,
    id_community INTEGER NOT NULL,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ---- manager / member / individual / company --------------------------------
-- The participant identity the generated annexes are filled from (Phase 2).
-- Mirrors crm-backend/src/modules/members/domain/member.models.ts. A member is
-- exactly one of individual|company, keyed on the same id (joined-table
-- inheritance), so both are LEFT JOINed and one side is always NULL.
CREATE TABLE IF NOT EXISTS manager (
    id           INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name         VARCHAR(255),
    email        VARCHAR(255),
    id_community INTEGER,
    created_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS member (
    id                  INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name                VARCHAR(255) NOT NULL,
    member_type         INTEGER NOT NULL,   -- 1=INDIVIDUAL, 2=COMPANY
    status              INTEGER,            -- 1=ACTIVE, 2=INACTIVE, 3=PENDING
    iban                VARCHAR(255),
    id_home_address     INTEGER,
    id_billing_address  INTEGER,
    id_community        INTEGER NOT NULL,
    created_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS individual (
    id            INTEGER PRIMARY KEY REFERENCES member (id),
    first_name    VARCHAR(255),
    nrn           VARCHAR(255),
    email         VARCHAR(255),
    phone_number  VARCHAR(255),
    social_rate   BOOLEAN NOT NULL DEFAULT FALSE,
    id_manager    INTEGER
);

CREATE TABLE IF NOT EXISTS company (
    id          INTEGER PRIMARY KEY REFERENCES member (id),
    vat_number  VARCHAR(255),
    id_manager  INTEGER
);

-- ---- meter / meter_data -----------------------------------------------------
-- Mirrors crm-backend/src/modules/meters/domain/meter.models.ts. `grd` is the
-- distribution-system operator (ELIA/AIEG/AIESH/ORES/RESA/REW) the CWaPE annexes
-- require per delivery point; `injection_status` / `production_chain` /
-- `total_generating_capacity` fill the production-installation sheets.
CREATE TABLE IF NOT EXISTS meter (
    ean                VARCHAR(64) PRIMARY KEY,
    meter_number       VARCHAR(255),
    id_address         INTEGER,
    tarif_group        INTEGER,
    phases_number      INTEGER,
    reading_frequency  INTEGER,
    id_community       INTEGER NOT NULL,
    created_at         TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at         TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- NOT NULLs and CHECKs are the core's (init.sql), for the columns read here. Its
-- `rate`, NOT NULL too, is not among them, and `id_member` has no foreign key:
-- the tests name members nobody created.
CREATE TABLE IF NOT EXISTS meter_data (
    id                        INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ean                       VARCHAR(255) NOT NULL REFERENCES meter (ean) ON DELETE CASCADE,
    id_member                 INTEGER,
    id_sharing_operation      INTEGER REFERENCES sharing_operation (id) ON DELETE SET NULL,
    -- 1 active, 2 inactive, 3 waiting for the GRD, 4 for the manager
    status                    INTEGER NOT NULL CHECK (status IN (1, 2, 3, 4)),
    -- 1=Résidentiel, 2=Professionnel, 3=Industriel
    client_type               INTEGER NOT NULL CHECK (client_type IN (1, 2, 3)),
    -- NULL for a pure consumer
    injection_status          INTEGER CHECK (injection_status IN (1, 2, 3, 4)),
    production_chain          INTEGER CHECK (production_chain IN (1, 2, 3, 4, 5, 6, 7)),
    total_generating_capacity DOUBLE PRECISION,
    grd                       VARCHAR(255),
    start_date                DATE NOT NULL,
    end_date                  DATE,
    id_community              INTEGER NOT NULL REFERENCES community (id) ON DELETE CASCADE,
    created_at                TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at                TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_meter_data_op ON meter_data (id_sharing_operation);

-- ---- app_user ---------------------------------------------------------------
-- Mirrors shared/models/crm_models.py::AppUserModel. Only the columns the
-- audit log service reads — auth_user_id -> (id, email) — are present.
CREATE TABLE IF NOT EXISTS app_user (
    id            INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    auth_user_id  VARCHAR(255) NOT NULL UNIQUE,
    email         VARCHAR(256) NOT NULL,
    -- Preferred language, resolved onto every queued email at enqueue time.
    locale        VARCHAR(8)   NULL,
    -- Denormalised onto the queued row as the recipient display name.
    first_name    TEXT         NULL,
    last_name     TEXT         NULL
);

-- ---- user_member_link -------------------------------------------------------
-- Which portal identity represents which member. Mirrors
-- crm-backend/database_script/init.sql. Carries NO id_community: community
-- scope comes from member.id_community, which is why every query joining this
-- table must also filter the member.
--
-- Needed here because `GET /filings/mine` resolves the caller to their member
-- id(s) through it — the row filter that makes decision B4 enforceable.
CREATE TABLE IF NOT EXISTS user_member_link (
    id        INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_user   INTEGER NOT NULL REFERENCES app_user (id) ON DELETE CASCADE,
    id_member INTEGER NOT NULL REFERENCES member (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_user_member_link_user ON user_member_link (id_user);
CREATE INDEX IF NOT EXISTS idx_user_member_link_member ON user_member_link (id_member);

-- ---- audit_log --------------------------------------------------------------
-- Mirrors core/database/models.py::AuditLogModel and the production DDL in
-- crm-backend/database_script/2026-05-27_audit_log.sql. Append-only by
-- convention. Indexes from the production migration are omitted here — they
-- exist only to keep production reads fast and don't affect test correctness.
CREATE TABLE IF NOT EXISTS audit_log (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_community INTEGER REFERENCES community(id) ON DELETE CASCADE,
    timestamp    TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    action       VARCHAR(128) NOT NULL,
    source       VARCHAR(32)  NOT NULL,
    entity_type  VARCHAR(64)  NOT NULL,
    entity_id    VARCHAR(64),
    user_id      INTEGER,
    user_email   VARCHAR(256),
    payload      JSONB        NOT NULL DEFAULT '{}'::jsonb,
    idempotency_key VARCHAR(128)
);
-- crm-backend/database_script/2026-12-24_audit_log_idempotency_key.sql: this one
-- decides what an insert does, so it is here.
CREATE UNIQUE INDEX IF NOT EXISTS uq_audit_log_idempotency_key
    ON audit_log (idempotency_key) WHERE idempotency_key IS NOT NULL;

-- ---- community_user ---------------------------------------------------------
-- Mirrors crm-backend's community_user join table. Read to narrow a
-- notification fan-out to a community's managers.
CREATE TABLE IF NOT EXISTS community_user (
    id_community INTEGER REFERENCES community(id) ON DELETE CASCADE,
    id_user      INTEGER REFERENCES app_user(id) ON DELETE CASCADE,
    role         VARCHAR(50) NOT NULL,
    PRIMARY KEY (id_community, id_user)
);

-- ---- notification -----------------------------------------------------------
-- Mirrors crm-backend's production DDL. This service only INSERTs one row per
-- recipient through core/notifications; reads are served by crm-backend.
CREATE TABLE IF NOT EXISTS notification (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_community INTEGER REFERENCES community(id) ON DELETE CASCADE,
    id_user      INTEGER NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    type         VARCHAR(128) NOT NULL,
    data         JSONB        NOT NULL DEFAULT '{}'::jsonb,
    read_at      TIMESTAMPTZ,
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

-- ---- notification delivery layer ---------------------------------------------
-- Mirrors crm-backend/database_script/2026-08-03_notification_delivery.sql.
-- `core/notifications` writes one outbound_message per emailable recipient and
-- reads notification_preference to decide what is deliverable. Sending and the
-- suppression check belong to the notification-dispatch worker; email_suppression
-- is mirrored here only so the schema stays a faithful copy.
CREATE TABLE IF NOT EXISTS outbound_message (
    id              BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_notification BIGINT NULL REFERENCES notification(id) ON DELETE SET NULL,
    id_community    INTEGER NULL REFERENCES community(id) ON DELETE CASCADE,
    channel         SMALLINT     NOT NULL CHECK (channel IN (1, 2)),
    recipient       VARCHAR(320) NOT NULL,
    recipient_name  VARCHAR(255) NULL,
    locale          VARCHAR(8)   NOT NULL DEFAULT '',
    type            VARCHAR(128) NOT NULL,
    category        SMALLINT     NOT NULL CHECK (category IN (1, 2)),
    data            JSONB        NOT NULL DEFAULT '{}'::jsonb,
    dedupe_key      VARCHAR(200) NOT NULL,
    status          SMALLINT     NOT NULL DEFAULT 1 CHECK (status IN (1, 2, 3, 4, 5)),
    attempts        SMALLINT     NOT NULL DEFAULT 0,
    last_error      TEXT         NULL,
    scheduled_for   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    claimed_at      TIMESTAMPTZ  NULL,
    sent_at         TIMESTAMPTZ  NULL,
    created_at      TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_outbound_message_dedupe
    ON outbound_message (dedupe_key);
CREATE INDEX IF NOT EXISTS ix_outbound_message_due
    ON outbound_message (scheduled_for) WHERE status = 1;
CREATE INDEX IF NOT EXISTS ix_outbound_message_stale
    ON outbound_message (claimed_at) WHERE status = 5;

CREATE TABLE IF NOT EXISTS email_suppression (
    email      VARCHAR(320) PRIMARY KEY,
    reason     SMALLINT     NOT NULL CHECK (reason IN (1, 2, 3, 4)),
    detail     TEXT         NULL,
    created_at TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS notification_preference (
    id_user     INTEGER      NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
    type_prefix VARCHAR(128) NOT NULL,
    channel     SMALLINT     NOT NULL CHECK (channel IN (1, 2)),
    -- 1 IMMEDIATE, 3 OFF
    mode        SMALLINT     NOT NULL CHECK (mode IN (1, 3)),

    PRIMARY KEY (id_user, type_prefix, channel)
);

-- ---- allocation_key / sharing_operation_key ---------------------------------
-- The key applied to each operation, which the procedures engine photographs
-- for the baseline (status 1 = approved). Mirrors crm-backend
-- database_script/init.sql; only what the photo reads.
CREATE TABLE IF NOT EXISTS allocation_key (
    id           INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name         VARCHAR(255) NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    id_community INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sharing_operation_key (
    id                   INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_sharing_operation INTEGER NOT NULL REFERENCES sharing_operation (id) ON DELETE CASCADE,
    id_key               INTEGER NOT NULL REFERENCES allocation_key (id) ON DELETE CASCADE,
    start_date           DATE NOT NULL,
    end_date             DATE,
    status               INTEGER NOT NULL CHECK (status IN (1, 2, 3)),
    id_community         INTEGER NOT NULL
);

-- A key's iterations and each one's consumers, which the key description
-- (piece key_description) lays out. Shares are fractions, as the CRM stores
-- them. Mirrors crm-backend database_script/init.sql; only what the read uses.
CREATE TABLE IF NOT EXISTS iteration (
    id                          INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    number                      INTEGER NOT NULL,
    energy_allocated_percentage FLOAT NOT NULL,
    id_key                      INTEGER NOT NULL REFERENCES allocation_key (id) ON DELETE CASCADE,
    id_community                INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS consumer (
    id                          INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name                        VARCHAR(255) NOT NULL,
    energy_allocated_percentage FLOAT NOT NULL,
    id_iteration                INTEGER NOT NULL REFERENCES iteration (id) ON DELETE CASCADE,
    id_community                INTEGER NOT NULL
);

-- ---- regulatory_link_status -------------------------------------------------
-- The one CRM table this service WRITES beyond audit/notification: its effects
-- port opens episodes and moves the four effect columns (the real role has
-- INSERT + UPDATE on those columns only; see monorepo
-- postgres/provision/30-crm-grants.sql). Mirrors
-- crm-backend/database_script/2026-10-29_regulatory_link_status.sql, EXCLUDE
-- included: "one EAN pending/authorised/active in a single operation per date"
-- is the constraint the effects port must surface, so a test without it would
-- prove nothing. The updated_at trigger is left out (the CRM's trigger function
-- does not exist here).
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE IF NOT EXISTS regulatory_link_status (
    id                   BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    id_community         INT NOT NULL REFERENCES community (id) ON DELETE CASCADE,
    id_sharing_operation INT NOT NULL REFERENCES sharing_operation (id) ON DELETE CASCADE,
    subject_type         SMALLINT NOT NULL CHECK (subject_type IN (1, 2)),
    subject_ref          VARCHAR(64) NOT NULL,
    id_dossier_origin    BIGINT NOT NULL,
    regulatory_status    SMALLINT NOT NULL,
    valid_from           DATE,
    valid_to             DATE,
    regulatory_ref       VARCHAR(64),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- 2026-12-24_regulatory_episode_no.sql: the stays of one procedure.
    episode_no           SMALLINT NOT NULL DEFAULT 1,
    CONSTRAINT ck_regulatory_link_status_code CHECK (regulatory_status BETWEEN 1 AND 9),
    CONSTRAINT ck_regulatory_link_episode_no CHECK (episode_no >= 1),
    CONSTRAINT uq_regulatory_link_episode
        UNIQUE (id_dossier_origin, subject_type, subject_ref, episode_no),
    CONSTRAINT ck_regulatory_link_validity
        CHECK (valid_from IS NULL OR valid_to IS NULL OR valid_from <= valid_to),
    CONSTRAINT ex_regulatory_link_one_operation EXCLUDE USING gist (
        subject_ref WITH =,
        daterange(valid_from, valid_to, '[]') WITH &&
    ) WHERE (subject_type = 1 AND regulatory_status IN (2, 3, 4, 5))
);

CREATE INDEX IF NOT EXISTS ix_regulatory_link_operation
    ON regulatory_link_status (id_community, id_sharing_operation);

-- The core's alignment trigger, verbatim: an episode written ACTIVE turns the
-- waiting meter_data rows of ONE stay of the meter in that operation (those that
-- follow one another without a day out) ACTIVE from valid_from
-- (crm-backend/database_script/2026-11-01_regulatory_meter_alignment.sql, the
-- function as 2026-12-24_regulatory_episode_no.sql has it), so the effect tests
-- see the CRM's own status follow the procedure.
CREATE OR REPLACE FUNCTION meter_data_split(p_id INT, p_at DATE) RETURNS INT
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $$
DECLARE
    v_columns TEXT;
    v_new_id  INT;
BEGIN
    SELECT string_agg(quote_ident(attname), ', ' ORDER BY attnum)
      INTO v_columns
      FROM pg_attribute
     WHERE attrelid = 'meter_data'::regclass
       AND attnum > 0
       AND NOT attisdropped
       AND attidentity = ''
       AND attgenerated = ''
       AND attname NOT IN ('id', 'start_date', 'created_at', 'updated_at');
    EXECUTE format(
        'INSERT INTO meter_data (start_date, %1$s) SELECT $2, %1$s FROM meter_data WHERE id = $1 RETURNING id',
        v_columns
    ) INTO v_new_id USING p_id, p_at;
    UPDATE meter_data SET end_date = p_at - 1 WHERE id = p_id;
    RETURN v_new_id;
END;
$$;
REVOKE ALL ON FUNCTION meter_data_split(INT, DATE) FROM PUBLIC;

CREATE OR REPLACE FUNCTION align_meter_data_with_regulatory() RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    r        RECORD;
    v_target INT;
    v_next   DATE;  -- the day the next row of the same stay starts on
BEGIN
    FOR r IN
        SELECT id, start_date, end_date, status
          FROM meter_data
         WHERE id_community = NEW.id_community
           AND id_sharing_operation = NEW.id_sharing_operation
           AND ean = NEW.subject_ref
           AND (end_date IS NULL OR end_date >= NEW.valid_from)
           AND (NEW.valid_to IS NULL OR start_date <= NEW.valid_to)
         ORDER BY start_date
         FOR UPDATE
    LOOP
        EXIT WHEN r.start_date <> v_next;  -- out in between: another stay (never on the first row, v_next is NULL)
        v_next := r.end_date + 1;
        CONTINUE WHEN r.status NOT IN (3, 4);
        v_target := r.id;
        IF r.start_date < NEW.valid_from THEN
            v_target := meter_data_split(r.id, NEW.valid_from);
        END IF;
        IF NEW.valid_to IS NOT NULL AND (r.end_date IS NULL OR r.end_date > NEW.valid_to) THEN
            PERFORM meter_data_split(v_target, NEW.valid_to + 1);
        END IF;
        UPDATE meter_data SET status = 1 WHERE id = v_target;
    END LOOP;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS align_meter_data_on_activation ON regulatory_link_status;
CREATE TRIGGER align_meter_data_on_activation
    AFTER INSERT OR UPDATE OF regulatory_status, valid_from, valid_to ON regulatory_link_status
    FOR EACH ROW
    WHEN (NEW.subject_type = 1 AND NEW.regulatory_status = 5 AND NEW.valid_from IS NOT NULL)
    EXECUTE FUNCTION align_meter_data_with_regulatory();
