-- The health roll-up (every /health) and the incident evaluation (after every
-- mail sync) look for dead-lettered ingestion items and attachments. No index
-- held that status, so each look read the whole of email_ingestion_items and
-- attachments: on production's 300 MB database the idle process read about
-- 35 MB a minute through these scans and others like them, from a ~50 MB file
-- cache over a disk that serves ~20 random reads a second (2026-11-29).
-- Partial indexes hold only the dead letters, normally none, so the looks read
-- an empty index and writes of every other status never touch them.
CREATE INDEX email_ingestion_items_dead_letter_idx ON email_ingestion_items (integration_id)
    WHERE acquisition_status = 'dead_letter';
CREATE INDEX attachments_dead_letter_idx ON attachments (email_id)
    WHERE ingestion_status = 'dead_letter';
