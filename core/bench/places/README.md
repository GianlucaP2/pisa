# places benchmark (D-185)

Google is the reference; free alternatives are compared against it. Run by the local architect on the
owner's server with the operator's key. It is never run in CI or against the network from a build session.

## Run

    cd core
    export PISA_BENCH_GOOGLE_API_KEY=...        # the operator's Google key: the only variable
    uv run python -m bench.places --dry-run                    # print the plan and its price, call nothing
    uv run python -m bench.places --out ../places-bench.json   # 21 queries (English)
    uv run python -m bench.places --with-italian --out ...     # 42 queries (adds the Italian phrasing)

Options: `--max-google-calls N` (default 100; a plan over it is refused before any call), `--queries FILE`,
`--enable-foursquare` (see below). Exit 2 means refused (over the maximum, or no key).

## Queries

`queries.json` is fixed and synthetic: Florence, Rome and Milan (each with a fixed centre) times breakfast,
lunch, aperitivo, dinner, bar, pharmacy and museum = 21 base queries, plus the same 21 in Italian = 42.
At most 100 queries a run, enforced on load. Regenerate with `python bench/places/gen_queries.py`.

## Cost

One Google Text Search call per query. The field mask (id, name, point, hours, phone, website, photos,
rating count) is billed as **Text Search Enterprise**, $0.035 a call, 1,000 free calls a month.
List prices: Pro $0.032 (5,000 free), Enterprise $0.035 (1,000 free), Enterprise + Atmosphere $0.040 (1,000
free). Expected cost: 21 calls = $0.735, 42 calls = $1.47 at list price, and $0 while the month's 1,000
Enterprise calls are not used up. The run prints its plan first. The EUR 20 a month cap is the owner's
billing alert in Google Cloud, not enforced here. Nothing from Google is cached.

## Scores (per provider and query)

- answered: at least one result;
- overlap with Google: the same place when within 75 m and the names match fuzzily (accent- and case-folded;
  difflib similarity >= 0.75, or all words of the shorter name are in the other); recall (share of Google's
  results found) and precision;
- completeness: share of results with hours, phone, website, photos, reviews (a rating count), and the mean.

## Output

A JSON file with, per provider and query: status (`ok`, `skipped`, `error`), the place ids, five booleans a
place, the overlap and completeness scores; plus a per-provider summary. No names, addresses, coordinates or
text, from Google or anyone else (D-183: Google content is compared in memory only). Errors are recorded as
an exception class name.

## Providers

- google: pisa's connector (`connectors/google_maps.py`) with the benchmark's mask.
- osm: pisa's Photon connector. Public Photon answers carry no hours, phone, website, photos or ratings, so
  its completeness is near zero. Fair use: one request a second.
- overture: skipped, "needs a local extract" (see the class docstring in `providers.py`).
- foursquare: off by default. TODO(D-185): its terms must be read and approved first. The adapter is not
  written and no key or URL is in the code; the flag only changes the skip reason.

## Compliance

- Map data: (c) OpenStreetMap contributors, ODbL: keep the attribution wherever results are shown.
- Foursquare stays off until its terms are read and approved.
- Google content is never stored beyond place ids (Service Terms 15.3, 3.2.3(a)(iii)).
- Synthetic queries only: no user data.
