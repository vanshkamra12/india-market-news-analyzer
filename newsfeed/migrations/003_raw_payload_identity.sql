-- A feed that does not honour conditional GET re-serves every item on every poll. PIB
-- does exactly this (it emits a placeholder ETag and no Last-Modified), so at a 60s
-- Tier 0 floor an unchanged PIB feed would write 20 identical payload rows per minute.
--
-- Identity of a raw payload is its bytes. Re-observing the same bytes adds nothing, and
-- retaining the FIRST fetched_at is also the correct first-seen semantics: it records
-- when we could first have known, not when we last looked.
CREATE UNIQUE INDEX idx_raw_payloads_identity ON raw_payloads(source_id, payload_sha256);
