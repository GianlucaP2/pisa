"""The places benchmark (D-185): query count, scoring on synthetic fixtures, that nothing of Google's but its
place ids reaches the results file, and the refusal over the maximum of Google calls. Fake transports, no
network."""

import json
import math
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench.places import cost, queries, scoring
from bench.places.providers import GoogleProvider, OvertureProvider
from bench.places.run import main
from bench.places.scoring import Result
from pisa.connectors import osm
from tests.support.fake_secrets import google_api_key

FAKE_KEY = google_api_key("-test")  # a placeholder, built so no scanner reads it as a key

FLORENCE = (43.771, 11.256)
# Invented content that Google's fake sends and must never reach the results file.
G_NAME, G_ADDR, G_PHONE, G_SITE = (
    "Caffe Esempio Uno",
    "Via Esempio 1, 50100 Firenze",
    "+39 06 0000 0001",
    "https://uno.example.com",
)


def google_body(count: int = 2) -> dict[str, Any]:
    places = []
    for i in range(count):
        places.append(
            {
                "id": f"GPLACE{i}xyz",
                "displayName": {"text": G_NAME if i == 0 else f"Bar Inventato {i}"},
                "formattedAddress": G_ADDR,
                "location": {"latitude": 43.771 + i * 0.01, "longitude": 11.256},
                "nationalPhoneNumber": G_PHONE,
                "websiteUri": G_SITE,
                "regularOpeningHours": {"periods": [{"open": {"day": 1, "hour": 7, "minute": 0}}]},
                "photos": [{"name": f"places/GPLACE{i}xyz/photos/abcd1234"}],
                "userRatingCount": 120,
            }
        )
    return {"places": places}


def photon_body() -> dict[str, Any]:
    return {
        "features": [
            {
                "geometry": {"coordinates": [11.256, 43.771]},
                "properties": {"osm_type": "N", "osm_id": 111, "name": "Caffe Esempio", "osm_value": "cafe"},
            },
            {
                "geometry": {"coordinates": [11.3, 43.8]},
                "properties": {"osm_type": "W", "osm_id": 222, "name": "Altro Posto", "osm_value": "bar"},
            },
        ]
    }


class Net:
    """A fake transport: Google's and Photon's hosts."""

    def __init__(self, google_status: int = 200) -> None:
        self.google_calls: list[httpx.Request] = []
        self.other_calls: list[httpx.Request] = []
        self.google_status = google_status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "places.googleapis.com":
            self.google_calls.append(request)
            return httpx.Response(self.google_status, json=google_body())
        self.other_calls.append(request)
        return httpx.Response(200, json=photon_body())


@pytest.fixture(autouse=True)
def _fast_photon() -> Any:
    osm.reset()
    osm.limiter_for(osm.PHOTON_URL).interval = 0.0
    yield
    osm.reset()


# --- the queries -------------------------------------------------------------------------------------------


def test_the_query_file_is_fixed_and_within_the_limit() -> None:
    both = queries.load_queries(with_italian=True)
    base = queries.load_queries(with_italian=False)
    assert len(base) == 21 and len(both) == 42 <= queries.MAX_QUERIES
    assert {q.city for q in both} == {"florence", "rome", "milan"}
    assert {q.kind for q in both} == {
        "breakfast", "lunch", "aperitivo", "dinner", "bar", "pharmacy", "museum"
    }  # fmt: skip
    assert len({q.id for q in both}) == 42
    assert all(q.centre[0] > 41 for q in both)


def test_a_query_file_over_the_limit_is_refused(tmp_path: Path) -> None:
    data = json.loads(queries.QUERIES_PATH.read_text(encoding="utf-8"))
    data["queries"] = [{**data["queries"][0], "id": f"q{i}"} for i in range(101)]
    path = tmp_path / "q.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(queries.TooManyQueries):
        queries.load_queries(path, with_italian=True)


# --- the scores --------------------------------------------------------------------------------------------


def res(pid: str, name: str, lat: float, lon: float, **flags: bool) -> Result:
    return Result(pid, name, lat, lon, **flags)


def moved(lat: float, lon: float, north_m: float, east_m: float) -> tuple[float, float]:
    """A point some metres from a rounded one, so no literal carries a precise coordinate."""
    return lat + north_m / 111_320, lon + east_m / (111_320 * math.cos(math.radians(lat)))


def test_overlap_needs_75_metres_and_a_fuzzy_name() -> None:
    google = [
        res("g1", "Caffè Gilli", 43.769, 11.255),
        res("g2", "Farmacia Esempio", 43.7700, 11.2560),
        res("g3", "Museo Inventato", 43.7800, 11.2600),
    ]
    near = moved(43.769, 11.255, 5, 5)  # about 7 m from g1
    assert scoring.metres((43.769, 11.255), near) == pytest.approx(7.07, abs=0.1)
    other = [
        res("o1", "Gilli", *near),  # about 7 m, the name inside the other
        res("o2", "Farmacia Esempio", 43.7710, 11.2560),  # same name, 111 m away
        res("o3", "Pizzeria Altra", 43.7800, 11.2600),  # on the spot, another name
    ]
    score = scoring.overlap(google, other)
    assert score.pairs == [("o1", "g1")]
    assert score.of_google == 3 and score.of_other == 3
    assert score.recall == pytest.approx(1 / 3, abs=1e-3) and score.precision == pytest.approx(
        1 / 3, abs=1e-3
    )


def test_a_google_place_matches_once() -> None:
    google = [res("g1", "Bar Esempio", 43.0, 11.0)]
    other = [res("o1", "Bar Esempio", 43.0, 11.0), res("o2", "Bar Esempio", 43.0, 11.0)]
    assert scoring.overlap(google, other).pairs == [("o1", "g1")]


def test_overlap_is_none_when_google_found_nothing() -> None:
    assert scoring.overlap([], [res("o1", "A", 1.0, 1.0)]).recall is None


def test_completeness_counts_the_five_fields() -> None:
    full = res("a", "A", 1, 1, hours=True, phone=True, website=True, photos=True, reviews=True)
    part = res("b", "B", 1, 1, hours=True, website=True)
    score = scoring.completeness([full, part])
    assert score == {"hours": 1.0, "phone": 0.5, "website": 1.0, "photos": 0.5, "reviews": 0.5, "mean": 0.7}
    assert scoring.completeness([])["mean"] is None


# --- the cost guard ----------------------------------------------------------------------------------------


def test_the_plan_prices_the_calls_at_the_list_price() -> None:
    plan = cost.plan(21)
    assert plan.calls == 21 and plan.usd == pytest.approx(21 * 0.035)
    assert "21" in plan.text() and "0.035" in plan.text()
    assert cost.plan(42).usd == pytest.approx(1.47)


def test_a_run_over_the_maximum_is_refused_before_any_call(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    net = Net()
    out = tmp_path / "r.json"
    code = main(
        ["--with-italian", "--max-google-calls", "10", "--out", str(out)],
        transport=httpx.MockTransport(net),
        env={"PISA_BENCH_GOOGLE_API_KEY": FAKE_KEY},
    )
    assert code == 2 and not out.exists()
    assert net.google_calls == [] and net.other_calls == []
    assert "refus" in capsys.readouterr().err.lower()


def test_the_default_maximum_is_100() -> None:
    assert cost.DEFAULT_MAX_GOOGLE_CALLS == 100


def test_the_provider_itself_stops_at_the_maximum() -> None:
    net = Net()
    google = GoogleProvider(httpx.AsyncClient(transport=httpx.MockTransport(net)), FAKE_KEY, max_calls=1)
    q = queries.load_queries(with_italian=False)[0]

    import asyncio

    async def two() -> None:
        await google.search(q, q.centre, 3000)
        await google.search(q, q.centre, 3000)

    with pytest.raises(cost.OverBudget):
        asyncio.run(two())
    assert len(net.google_calls) == 1


def test_no_key_no_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    net = Net()
    code = main(["--out", str(tmp_path / "r.json")], transport=httpx.MockTransport(net), env={})
    assert code == 2 and net.google_calls == []


# --- a run, and what it writes -----------------------------------------------------------------------------


def run_once(tmp_path: Path, *extra: str) -> tuple[Net, dict[str, Any], str, str]:
    net = Net()
    out = tmp_path / "r.json"
    code = main(
        ["--out", str(out), *extra],
        transport=httpx.MockTransport(net),
        env={"PISA_BENCH_GOOGLE_API_KEY": FAKE_KEY},
    )
    assert code == 0
    text = out.read_text(encoding="utf-8")
    return net, json.loads(text), text, out.name


def test_google_asks_for_the_completeness_mask_only(tmp_path: Path) -> None:
    net, _, _, _ = run_once(tmp_path)
    assert len(net.google_calls) == 21
    mask = set(net.google_calls[0].headers["x-goog-fieldmask"].split(","))
    assert mask == {
        "places.id", "places.displayName", "places.location", "places.regularOpeningHours",
        "places.nationalPhoneNumber", "places.internationalPhoneNumber", "places.websiteUri",
        "places.photos", "places.userRatingCount",
    }  # fmt: skip
    assert net.google_calls[0].headers["x-goog-api-key"] == FAKE_KEY


def test_only_google_place_ids_and_scores_reach_the_results_file(tmp_path: Path) -> None:
    _, data, text, _ = run_once(tmp_path)
    for secret in (
        G_NAME,
        G_ADDR,
        G_PHONE,
        G_SITE,
        "Bar Inventato",
        "Via Esempio",
        FAKE_KEY,
        "Caffe Esempio",
    ):
        assert secret not in text
    assert "43.771" not in text and "11.256" not in text
    allowed = {
        "provider",
        "query_id",
        "status",
        "reason",
        "place_ids",
        "answered",
        "places",
        "overlap",
        "completeness",
    }
    google = [r for r in data["records"] if r["provider"] == "google"]
    assert len(google) == 21 and google[0]["place_ids"] == ["GPLACE0xyz", "GPLACE1xyz"]
    for record in data["records"]:
        assert set(record) <= allowed
        for place in record["places"]:
            assert set(place) == {"id", "hours", "phone", "website", "photos", "reviews"}
            assert all(isinstance(v, bool) for k, v in place.items() if k != "id")
    assert google[0]["places"][0] == {
        "id": "GPLACE0xyz", "hours": True, "phone": True, "website": True, "photos": True, "reviews": True
    }  # fmt: skip


def test_osm_is_scored_against_google_and_the_others_are_skipped(tmp_path: Path) -> None:
    net, data, _, _ = run_once(tmp_path)
    assert len(net.other_calls) == 21
    osm_rec = next(r for r in data["records"] if r["provider"] == "osm")
    assert osm_rec["answered"] and osm_rec["place_ids"]
    assert osm_rec["overlap"]["of_google"] == 2
    assert osm_rec["completeness"]["phone"] == 0.0  # Photon's answer carries no phone
    over = [r for r in data["records"] if r["provider"] == "overture"]
    assert {r["status"] for r in over} == {"skipped"} and over[0]["reason"] == OvertureProvider.REASON
    four = [r for r in data["records"] if r["provider"] == "foursquare"]
    assert {r["status"] for r in four} == {"skipped"}
    assert data["summary"]["google"]["queries"] == 21


def test_a_google_failure_is_recorded_as_a_code_and_never_its_words(tmp_path: Path) -> None:
    net = Net(google_status=403)
    out = tmp_path / "r.json"
    code = main(
        ["--out", str(out)],
        transport=httpx.MockTransport(net),
        env={"PISA_BENCH_GOOGLE_API_KEY": FAKE_KEY},
    )
    assert code == 0
    records = json.loads(out.read_text(encoding="utf-8"))["records"]
    g = next(r for r in records if r["provider"] == "google")
    assert g["status"] == "error" and g["reason"] == "PlaceProviderError" and g["place_ids"] == []


def test_dry_run_prints_the_plan_and_calls_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    net = Net()
    code = main(
        ["--dry-run", "--with-italian", "--out", str(tmp_path / "r.json")],
        transport=httpx.MockTransport(net),
        env={"PISA_BENCH_GOOGLE_API_KEY": FAKE_KEY},
    )
    assert code == 0 and net.google_calls == [] and net.other_calls == []
    assert "42" in capsys.readouterr().out
