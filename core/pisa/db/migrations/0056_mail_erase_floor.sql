-- The erase floor of the mail erases that finished before it existed (`services/mail_hold.py`): the newest
-- instant a finished one took mail before, as `domain.erase.at` gives it (the date's first instant in the
-- job's zone, never later than the moment they asked). No day ids: what those erases took is gone, so a
-- message with a date and no time on the floor's day stays out.
INSERT INTO app_settings (key, value, updated_at)
SELECT 'mail_erase_floor', jsonb_build_object('at', max(least(
           before::timestamp AT TIME ZONE tz, created_at + interval '1 microsecond'))), now()
FROM erase_jobs
WHERE family = 'mail' AND state = 'done'
HAVING count(*) > 0
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
WHERE (app_settings.value ->> 'at')::timestamptz < (EXCLUDED.value ->> 'at')::timestamptz;
