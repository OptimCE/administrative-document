-- ============================================================================
-- The key description, version 2: a pro rata participant reads « Dynamique au
-- prorata » (v1 printed « -100 % », the CRM's code), and an iteration reads the
-- share of the injection still available that it hands out, as in the app.
--
-- Runs after 0004, which writes version 1. Reference data for the dev stack and
-- the tests, which re-apply the seeds on every provisioning. An existing
-- database gets the same rows from migration 0007 (optimce-migrator 007), which
-- also moves the pieces not sent yet to version 2; this file writes no
-- schema_version. Coded values: region 1 = WAL. Idempotent.
-- ============================================================================

BEGIN;

-- One template in force at a time (uq_document_template_current): version 1
-- closes first. Its row and its bundle stay: what it rendered can be checked.
UPDATE document_template
   SET valid_to = DATE '2026-12-21'
 WHERE id_community IS NULL
   AND region = 1
   AND doc_type = 'key_description'
   AND version = 1
   AND valid_to IS NULL;

INSERT INTO document_template (
    id_community, region, doc_type, version, valid_from, valid_to,
    file_ref, mapping_json, output_format, label
) VALUES
    (NULL, 1, 'key_description', 2, DATE '2026-12-22', NULL,
     's3://optimce-templates/administrative-document/key_description/v2/',
     '{"engine": "jinja-html"}'::jsonb, 'pdf',
     'Description et formules de la cle de repartition (OptimCE)')
ON CONFLICT DO NOTHING;

COMMIT;
