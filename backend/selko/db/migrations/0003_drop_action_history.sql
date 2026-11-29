-- action_history has no reader and no writer: undo covers review decisions
-- only, through the proposals and calendar work they already own (ADR 0018).
-- The drop never destroys rows: if the table holds any, the CHECK below fails,
-- the migration rolls back and the process does not start, with the copy
-- taken before this migration (backups/pre-0003.db) beside it.
CREATE TEMP TABLE drop_guard_action_history (row_count INTEGER NOT NULL CHECK (row_count = 0));
INSERT INTO drop_guard_action_history SELECT count(*) FROM action_history;
DROP TABLE drop_guard_action_history;
DROP TABLE action_history;
