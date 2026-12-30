"""专栏只维护自己的派生表，原生账本和下游出箱的主键不受影响。"""
import json


def schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS column_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS columns(
            column_id TEXT PRIMARY KEY, code TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
            short_name TEXT, subtitle TEXT, category_rules_json TEXT, spine_json TEXT,
            updated_at TEXT, head_rev INTEGER NOT NULL DEFAULT 1, reading_minutes INTEGER
        );
        CREATE TABLE IF NOT EXISTS chapters(
            chapter_id TEXT PRIMARY KEY, column_id TEXT NOT NULL REFERENCES columns,
            step INTEGER NOT NULL, roman TEXT, title TEXT, ledger_table_json TEXT,
            UNIQUE(column_id, step)
        );
        CREATE TABLE IF NOT EXISTS clauses(
            clause_id TEXT PRIMARY KEY, column_id TEXT NOT NULL REFERENCES columns,
            chapter_id TEXT NOT NULL REFERENCES chapters, roman TEXT, chapter_title TEXT,
            order_num INTEGER NOT NULL, body_text TEXT NOT NULL, bullets_json TEXT NOT NULL DEFAULT '[]',
            has_dispute INTEGER NOT NULL DEFAULT 0, evidence_ids_json TEXT NOT NULL DEFAULT '[]',
            cross_links_json TEXT NOT NULL DEFAULT '[]', ledger_table_json TEXT,
            created_rev INTEGER NOT NULL, last_changed_rev INTEGER NOT NULL,
            last_action TEXT NOT NULL, last_delta_note TEXT NOT NULL DEFAULT '',
            UNIQUE(column_id, order_num)
        );
        CREATE TABLE IF NOT EXISTS topic_column_map(
            topic_id TEXT PRIMARY KEY, column_id TEXT NOT NULL REFERENCES columns,
            chapter_id TEXT NOT NULL REFERENCES chapters, assigned_by TEXT NOT NULL,
            updated_at TEXT, clause_id TEXT REFERENCES clauses, detail_json TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS clause_event_links(
            event_id TEXT PRIMARY KEY, topic_id TEXT NOT NULL REFERENCES topic_column_map,
            column_id TEXT NOT NULL REFERENCES columns, chapter_id TEXT NOT NULL REFERENCES chapters,
            clause_id TEXT NOT NULL REFERENCES clauses, tier TEXT NOT NULL CHECK(tier IN ('L1','L2'))
        );
        CREATE INDEX IF NOT EXISTS idx_links_clause ON clause_event_links(clause_id, tier);
        CREATE INDEX IF NOT EXISTS idx_links_topic ON clause_event_links(topic_id);
        CREATE TABLE IF NOT EXISTS event_contexts(
            event_id TEXT NOT NULL REFERENCES clause_event_links ON DELETE CASCADE,
            topic_id TEXT NOT NULL REFERENCES topic_column_map ON DELETE CASCADE,
            clause_id TEXT NOT NULL REFERENCES clauses, data_json TEXT NOT NULL,
            PRIMARY KEY(event_id,topic_id)
        );
        CREATE INDEX IF NOT EXISTS idx_contexts_clause ON event_contexts(clause_id,event_id);
        CREATE TABLE IF NOT EXISTS source_items(
            source_id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES clause_event_links ON DELETE CASCADE,
            clause_id TEXT NOT NULL REFERENCES clauses, sha256 TEXT NOT NULL, anchor INTEGER NOT NULL,
            sort_key TEXT NOT NULL, fingerprint TEXT NOT NULL, data_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sources_clause ON source_items(clause_id, sort_key DESC, source_id);
        CREATE INDEX IF NOT EXISTS idx_sources_event ON source_items(event_id);
        CREATE INDEX IF NOT EXISTS idx_sources_sha ON source_items(sha256, anchor);
        CREATE VIRTUAL TABLE IF NOT EXISTS fts_evidence USING fts5(tokens);
        CREATE TABLE IF NOT EXISTS citations(
            clause_id TEXT REFERENCES clauses, source_id TEXT REFERENCES source_items ON DELETE CASCADE,
            PRIMARY KEY(clause_id,source_id)
        );
        CREATE TABLE IF NOT EXISTS proof_contexts(
            source_id TEXT NOT NULL REFERENCES source_items ON DELETE CASCADE,
            event_id TEXT NOT NULL REFERENCES clause_event_links ON DELETE CASCADE,
            clause_id TEXT NOT NULL REFERENCES clauses, data_json TEXT NOT NULL,
            PRIMARY KEY(source_id,event_id)
        );
        CREATE INDEX IF NOT EXISTS idx_proof_contexts_clause ON proof_contexts(clause_id,event_id);
        CREATE TABLE IF NOT EXISTS clause_scope(
            clause_id TEXT NOT NULL REFERENCES clauses, sha256 TEXT NOT NULL,
            PRIMARY KEY(clause_id,sha256)
        );
        CREATE TABLE IF NOT EXISTS companies(
            source_id TEXT REFERENCES source_items ON DELETE CASCADE, clause_id TEXT REFERENCES clauses,
            company TEXT NOT NULL, data_json TEXT NOT NULL, PRIMARY KEY(source_id,company)
        );
        CREATE INDEX IF NOT EXISTS idx_companies_clause ON companies(clause_id,company);
        CREATE TABLE IF NOT EXISTS clause_revisions(
            rev_id INTEGER PRIMARY KEY AUTOINCREMENT, global_rev INTEGER NOT NULL,
            clause_id TEXT NOT NULL REFERENCES clauses, action_kind TEXT NOT NULL,
            prev_body_text TEXT, new_body_text TEXT, prev_bullets_json TEXT, new_bullets_json TEXT,
            added_evidence_ids_json TEXT, trigger_shas_json TEXT, delta_note TEXT, created_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_revisions_clause ON clause_revisions(clause_id,global_rev);
        CREATE TABLE IF NOT EXISTS pending_revisions(
            clause_id TEXT NOT NULL REFERENCES clauses,
            source_id TEXT NOT NULL REFERENCES source_items ON DELETE CASCADE,
            action_kind TEXT NOT NULL, priority INTEGER NOT NULL, queued_rev INTEGER NOT NULL,
            PRIMARY KEY(clause_id,source_id)
        );
        CREATE TABLE IF NOT EXISTS daily_editions(
            edition_rev INTEGER PRIMARY KEY, generated_at TEXT, scope_summary TEXT, sections_json TEXT,
            suspense_hits_json TEXT, coverage_receipt_json TEXT, metadata_json TEXT
        );
        CREATE TABLE IF NOT EXISTS read_watermarks(
            reader_id TEXT PRIMARY KEY, last_read_global_rev INTEGER NOT NULL DEFAULT 0,
            column_revs_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT
        );
        CREATE TABLE IF NOT EXISTS indexed_versions(sha256 TEXT PRIMARY KEY);
    """)


def get(db, key, default=None):
    row = db.execute("SELECT value FROM column_meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO column_meta VALUES (?,?)",
               (key, json.dumps(value, ensure_ascii=False)))
