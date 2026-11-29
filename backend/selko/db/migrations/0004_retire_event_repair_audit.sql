-- event_repair_audit has no writer since the repair tooling was removed, but
-- production holds its rows: the content-free audit trail (ids, action,
-- reason, actor, pre-change hashes) of a repair that was applied there. They
-- move, unchanged, into retired_rows, the one archive for rows of a retired
-- table, and the table leaves the live schema (ADR 0019). An owner's archived
-- rows go with the owner.
CREATE TABLE retired_rows (
    id INTEGER PRIMARY KEY,
    source_table TEXT NOT NULL,
    user_id TEXT,
    row_json TEXT NOT NULL CHECK (json_valid(row_json)),
    retired_at TEXT NOT NULL,
    CONSTRAINT retired_rows_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
) STRICT;
CREATE INDEX retired_rows_source_idx ON retired_rows (source_table);
CREATE INDEX retired_rows_user_idx ON retired_rows (user_id) WHERE (user_id IS NOT NULL);

INSERT INTO retired_rows (source_table, user_id, row_json, retired_at)
SELECT 'event_repair_audit', user_id,
       json_object('id', id, 'user_id', user_id, 'event_id', event_id, 'action', action,
                   'reason', reason, 'actor', actor, 'pre_change', json(pre_change),
                   'created_at', created_at),
       selko_now()
FROM event_repair_audit
ORDER BY created_at, id;

DROP TABLE event_repair_audit;
