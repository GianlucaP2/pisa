-- Apple's terms (Apple Developer Program License Agreement, Attachment 6): no Apple Map Data (coordinates,
-- points of interest) is kept on the server. 0.1.18 stopped the server's Apple Maps; 0.1.19 removes it, and
-- here what a server kept of Apple's goes. The places stay (notes, tasks and plans point at them): only the
-- values that came from Apple go. The phone's maps (`coords_source` 'phone') are Apple's Map Data too.
--
-- A note's copy of such a position goes with it (as a Google one does at 30 days); the owner's own words for
-- the place (the note's place_name) stay.
UPDATE place_notes SET lat = NULL, lon = NULL
WHERE place_id IN (SELECT id FROM places WHERE coords_source IN ('phone', 'apple'));
-- A place's name and address that came from Apple or the phone go: a row with Apple's id, or whose position
-- is the phone's or Apple's. pisa keeps no words of the owner's in `places` (theirs are in place_notes), so
-- none is lost. A name OpenStreetMap also gave (the row has its id: the same name, < 50 m) stays.
UPDATE places SET name = CASE WHEN osm_id IS NOT NULL THEN name END, address = NULL
WHERE coords_source IN ('phone', 'apple') OR apple_id IS NOT NULL;
UPDATE places SET lat = NULL, lon = NULL, coords_source = NULL, coords_at = NULL
WHERE coords_source IN ('phone', 'apple');
ALTER TABLE places DROP COLUMN apple_id;
ALTER TABLE places DROP CONSTRAINT places_coords_source_check;
ALTER TABLE places ADD CONSTRAINT places_coords_source_check
    CHECK (coords_source = ANY (ARRAY['google'::text, 'osm'::text]));
-- Apple Maps is no longer a place provider: its row, and the stored Apple Maps key (the owner's .p8, which no
-- code reads any more).
DELETE FROM place_providers WHERE provider = 'apple';
ALTER TABLE place_providers DROP CONSTRAINT place_providers_provider_check;
ALTER TABLE place_providers ADD CONSTRAINT place_providers_provider_check
    CHECK (provider = ANY (ARRAY['google'::text, 'tavily'::text, 'osm'::text, 'openrouteservice'::text]));
DELETE FROM server_secrets WHERE name = 'maps';
-- The place order loses Apple; one left empty is Google's, the default.
UPDATE app_settings SET value = jsonb_set(value, '{places,search}', coalesce((
    SELECT jsonb_agg(e ORDER BY n)
    FROM jsonb_array_elements(value #> '{places,search}') WITH ORDINALITY AS a (e, n)
    WHERE e <> '"apple"'::jsonb
), '["google"]'::jsonb))
WHERE key = 'settings' AND jsonb_typeof(value #> '{places,search}') = 'array'
    AND value #> '{places,search}' ? 'apple';
UPDATE app_settings SET value = jsonb_set(value, '{places,routes}', coalesce((
    SELECT jsonb_agg(e ORDER BY n)
    FROM jsonb_array_elements(value #> '{places,routes}') WITH ORDINALITY AS a (e, n)
    WHERE e <> '"apple"'::jsonb
), '["google"]'::jsonb))
WHERE key = 'settings' AND jsonb_typeof(value #> '{places,routes}') = 'array'
    AND value #> '{places,routes}' ? 'apple';
-- The city at a point (OpenStreetMap's reverse lookup, ODbL), kept per ~1 km cell and language and asked
-- again after 30 days (`PlacesService.city_at`): a briefing a day must not be a lookup a day (Nominatim's
-- policy discourages periodic requests from apps). City null: OpenStreetMap names none there.
CREATE TABLE place_cities (
    cell text NOT NULL,
    lang text NOT NULL,
    city text,
    looked_up_at timestamptz NOT NULL,
    PRIMARY KEY (cell, lang)
);
