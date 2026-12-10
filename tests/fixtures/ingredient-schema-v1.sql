-- Ingredient schema shipped in 3e095bf.
CREATE TABLE ingredient_evidence (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_kind      TEXT NOT NULL CHECK (subject_kind IN ('gtin', 'internal')),
    subject_key       TEXT NOT NULL,
    source            TEXT NOT NULL CHECK (source IN ('off', 'manual')),
    origin            TEXT NOT NULL CHECK (origin IN ('off_api_v3', 'off_products_import',
                                          'package_label', 'supplier_doc', 'manufacturer_doc')),
    verification      TEXT NOT NULL CHECK (verification IN ('community', 'owner_verified', 'unverified')),
    outcome           TEXT NOT NULL CHECK (outcome IN ('found', 'found_no_ingredients', 'not_found',
                                           'code_mismatch', 'code_unverified')),
    product_name      TEXT,
    brand             TEXT,
    ingredients_text  TEXT,
    ingredients_lang  TEXT,
    contains_json     TEXT,
    may_contain_json  TEXT,
    free_from_json    TEXT,
    free_from_quote   TEXT,
    nutrition_json    TEXT,
    returned_code     TEXT,
    source_url        TEXT,
    source_revision   TEXT,
    attachment_sha256 TEXT,
    attachment_path   TEXT,
    recorded_by       TEXT,
    note              TEXT,
    raw_json          TEXT,
    observed_at       TEXT NOT NULL,
    recorded_at       TEXT NOT NULL,
    content_sha256    TEXT NOT NULL,
    ingest_version    TEXT NOT NULL,
    UNIQUE (source, subject_kind, subject_key, observed_at, content_sha256),
    CHECK (free_from_json IS NULL OR (source = 'manual' AND verification = 'owner_verified'
                                      AND free_from_quote IS NOT NULL AND recorded_by IS NOT NULL))
);
CREATE INDEX idx_ingredient_evidence_subject
    ON ingredient_evidence (subject_kind, subject_key, source, observed_at);
CREATE TABLE ingredient_name_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name_key TEXT NOT NULL, name_display TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('confirm', 'revoke')),
    gtin TEXT, recorded_by TEXT, note TEXT, recorded_at TEXT NOT NULL,
    CHECK ((action = 'confirm' AND gtin IS NOT NULL) OR (action = 'revoke' AND gtin IS NULL))
);
CREATE INDEX idx_ingredient_name_links_key ON ingredient_name_links (name_key, id);
CREATE TABLE ingredient_retractions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    evidence_id INTEGER NOT NULL UNIQUE REFERENCES ingredient_evidence (id),
    reason TEXT NOT NULL, recorded_by TEXT, recorded_at TEXT NOT NULL
);
CREATE TABLE ingredient_off_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('request', 'cooldown')),
    at REAL NOT NULL,
    until REAL,
    barcode TEXT
);
CREATE INDEX idx_ingredient_off_requests_at ON ingredient_off_requests (kind, at);
CREATE TABLE ingredient_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TRIGGER trg_ingredient_evidence_no_update BEFORE UPDATE ON ingredient_evidence BEGIN SELECT RAISE(ABORT, 'ingredient_evidence is append-only'); END;
CREATE TRIGGER trg_ingredient_evidence_no_delete BEFORE DELETE ON ingredient_evidence BEGIN SELECT RAISE(ABORT, 'ingredient_evidence is append-only'); END;
CREATE TRIGGER trg_ingredient_evidence_no_replace_id BEFORE INSERT ON ingredient_evidence WHEN EXISTS (SELECT 1 FROM ingredient_evidence WHERE id = NEW.id) BEGIN SELECT RAISE(ABORT, 'ingredient_evidence is append-only'); END;
CREATE TRIGGER trg_ingredient_name_links_no_update BEFORE UPDATE ON ingredient_name_links BEGIN SELECT RAISE(ABORT, 'ingredient_name_links is append-only'); END;
CREATE TRIGGER trg_ingredient_name_links_no_delete BEFORE DELETE ON ingredient_name_links BEGIN SELECT RAISE(ABORT, 'ingredient_name_links is append-only'); END;
CREATE TRIGGER trg_ingredient_name_links_no_replace_id BEFORE INSERT ON ingredient_name_links WHEN EXISTS (SELECT 1 FROM ingredient_name_links WHERE id = NEW.id) BEGIN SELECT RAISE(ABORT, 'ingredient_name_links is append-only'); END;
CREATE TRIGGER trg_ingredient_retractions_no_update BEFORE UPDATE ON ingredient_retractions BEGIN SELECT RAISE(ABORT, 'ingredient_retractions is append-only'); END;
CREATE TRIGGER trg_ingredient_retractions_no_delete BEFORE DELETE ON ingredient_retractions BEGIN SELECT RAISE(ABORT, 'ingredient_retractions is append-only'); END;
CREATE TRIGGER trg_ingredient_retractions_no_replace_id BEFORE INSERT ON ingredient_retractions WHEN EXISTS (SELECT 1 FROM ingredient_retractions WHERE id = NEW.id) BEGIN SELECT RAISE(ABORT, 'ingredient_retractions is append-only'); END;
CREATE TRIGGER trg_ingredient_evidence_dedupe BEFORE INSERT ON ingredient_evidence WHEN EXISTS (SELECT 1 FROM ingredient_evidence WHERE source = NEW.source AND subject_kind = NEW.subject_kind AND subject_key = NEW.subject_key AND observed_at = NEW.observed_at AND content_sha256 = NEW.content_sha256) BEGIN SELECT RAISE(IGNORE); END;
CREATE TRIGGER trg_ingredient_retractions_once BEFORE INSERT ON ingredient_retractions WHEN EXISTS (SELECT 1 FROM ingredient_retractions WHERE evidence_id = NEW.evidence_id) BEGIN SELECT RAISE(ABORT, 'evidence already retracted'); END;
INSERT INTO ingredient_meta VALUES ('schema_version', '1');
