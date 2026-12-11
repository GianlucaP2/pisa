-- D-183: pisa keeps of a Google place only its place_id and its coordinates (30 days). Google's details (hours,
-- phone, website, reviews, summaries) were kept 24 hours in place_cache; they are read again at each open now.
-- The rows a 0.1.17 server left are removed with this release.
DELETE FROM place_cache WHERE provider = 'google';
-- Google's name and address are no label of pisa's either: a place known only from Google keeps its place_id
-- and its coordinates, and its name is read from Google when it is shown. `name` becomes nullable (the least
-- change: an empty name would read as a label). A place Apple or OpenStreetMap found keeps its name: it matched
-- that provider's own id, or that provider's name. Its address may be Google's (the first provider's stayed):
-- the address of every place linked to Google goes; Apple's comes back at its next search. The category stays:
-- it is pisa's key for Google's type (`category_key`), not Google's text.
ALTER TABLE places ALTER COLUMN name DROP NOT NULL;
UPDATE places SET name = NULL WHERE google_place_id IS NOT NULL AND apple_id IS NULL AND osm_id IS NULL;
UPDATE places SET address = NULL WHERE google_place_id IS NOT NULL;
