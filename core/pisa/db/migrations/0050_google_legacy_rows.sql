-- D-183 (E1's S1): what pisa's web research of a Google place said, as 0.1.17 kept it in place_insights, was
-- built on Google's name, address and reviews (a 24-hour or 30-day row). Those rows go; a place's research is
-- made again when it is asked for. The insights of a place Apple or OpenStreetMap gave alone stay. The
-- conversations' rows of 0.1.17 (messages, research_findings) are rewritten by a job at the worker's start
-- (`services/google_legacy.py`): it reads the places' names in their tool results, which SQL can't.
DELETE FROM place_insights WHERE place_id IN (SELECT id FROM places WHERE google_place_id IS NOT NULL);
-- D-183 (E1's S4, A1's ruling A): a place note's position, when its place is Google's, is the place's copy of
-- Google's coordinates and goes with them at 30 days (`places.prune`). It is read again when the notes are
-- opened (`PlaceNotesService.listed`), not by a background job: so it may be empty.
ALTER TABLE place_notes ALTER COLUMN lat DROP NOT NULL;
ALTER TABLE place_notes ALTER COLUMN lon DROP NOT NULL;
