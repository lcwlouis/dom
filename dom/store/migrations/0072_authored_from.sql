-- Where `messages.authored` became meaningful. 0045 added it with DEFAULT 0 and no backfill, so an owner row from
-- before it reads as not his own words. Nothing kept whether such a row was forwarded, so instead of guessing per row,
-- keep the first row the column marked his own (every owner message he typed since 0045 is marked): rows before it say
-- nothing through their 0. A database with no such row starts after its last row (a new one: from the start). A
-- forward recorded between 0045 and his first typed message after it is read as his; nothing else is rewritten.
INSERT OR REPLACE INTO kv (key, value, updated_at) VALUES (
    'authored_from',
    CAST(COALESCE(
        (SELECT MIN(id) FROM messages WHERE authored = 1),
        (SELECT MAX(id) + 1 FROM messages),
        0
    ) AS TEXT),
    strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')
);

PRAGMA user_version = 73;
