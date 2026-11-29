-- A storyline's source is the source of the item that opened it. The linker left it out of the INSERT, so a
-- storyline a chat turn or a calendar entry opened carried the column's default, `mail`, and a mail disconnect
-- deleted it too. New rows now set it at birth; this corrects the rows that can be told by their first event
-- (the earliest event's item), and leaves the others (no event with an item) as they are. Numbers only.
DO $$
DECLARE
    fixed integer;
    unknown integer;
BEGIN
    WITH first_item AS (
        SELECT DISTINCT ON (se.storyline_id) se.storyline_id, i.source
        FROM storyline_event se
        JOIN source_item i ON i.id = se.item_id
        ORDER BY se.storyline_id, se.created_at, se.id
    )
    UPDATE storyline s SET source = f.source
    FROM first_item f
    WHERE s.id = f.storyline_id AND s.source <> f.source;
    GET DIAGNOSTICS fixed = ROW_COUNT;
    SELECT count(*) INTO unknown FROM storyline s
    WHERE s.source = 'mail'
      AND NOT EXISTS (SELECT 1 FROM storyline_event se WHERE se.storyline_id = s.id AND se.item_id IS NOT NULL);
    RAISE NOTICE 'storyline source: % corrected, % left as mail with no item to tell by', fixed, unknown;
END
$$;
