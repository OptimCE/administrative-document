-- ============================================================================
-- Migration 0007 — the key description, version 2.
--
--   * document_template: key_description v2 comes into force and v1 closes. A
--     pro rata participant reads « Dynamique au prorata » (v1 printed « -100 % »,
--     the CRM's code), and an iteration reads the share of the injection still
--     available that it hands out, as in the app.
--   * document: a key description whose procedure is not sent yet moves from v1
--     to v2. A piece keeps the form it was born with, but v1 formats every part
--     as a number: with the word the pre-fill now gives, its render fails. A
--     sent piece keeps v1, and so does every version already rendered.
--
-- Upload the v2 bundle first, and apply this just BEFORE the new API image: v1
-- cannot render what that image sends. Until it runs, v2 refuses the old image's
-- -100 for a pro rata consumer, and shows its parts of the whole injection under
-- the new column title: do not leave the two apart.
--
-- Idempotent and forward-only. Seed 0005 writes the same template rows on the
-- dev stack; either order is harmless.
-- ============================================================================

BEGIN;

-- One template in force at a time (uq_document_template_current): v1 closes first.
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

-- A community's own template (id_community set) is its own business.
UPDATE document AS piece
   SET id_template = v2.id
  FROM document_template AS v1, document_template AS v2, dossier
 WHERE v1.id_community IS NULL AND v1.region = 1
   AND v1.doc_type = 'key_description' AND v1.version = 1
   AND v2.id_community IS NULL AND v2.region = 1
   AND v2.doc_type = 'key_description' AND v2.version = 2
   AND piece.id_template = v1.id
   AND dossier.id = piece.id_dossier
   AND dossier.frozen_at IS NULL;

INSERT INTO schema_version (version, description)
VALUES (7, 'Key description v2: pro rata in words, share of the available injection')
ON CONFLICT DO NOTHING;

COMMIT;
