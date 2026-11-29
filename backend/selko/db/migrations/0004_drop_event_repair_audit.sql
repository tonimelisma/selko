-- event_repair_audit has no writer: the duplicate-repair tooling it audited
-- is gone and its repair was never applied. The drop never destroys rows: if
-- the table holds any, the CHECK below fails, the migration rolls back and the
-- process does not start, with the copy taken before this migration
-- (backups/pre-0004.db) beside it.
CREATE TEMP TABLE drop_guard_event_repair_audit (row_count INTEGER NOT NULL CHECK (row_count = 0));
INSERT INTO drop_guard_event_repair_audit SELECT count(*) FROM event_repair_audit;
DROP TABLE drop_guard_event_repair_audit;
DROP TABLE event_repair_audit;
