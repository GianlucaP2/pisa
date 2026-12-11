"""The runner: plan and price the Google calls, refuse over the maximum, run every query on Google and on the
other providers, score each in memory, and write place ids and scores only.

What is written (D-183, D-185): for each provider and query, the place ids it answered, five booleans a place
(hours, phone, website, photos, reviews) and the scores. Never a name, an address, a point or a text, and
nothing of the other providers' content. Nothing from Google is cached."""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from bench.places import cost, scoring
from bench.places.providers import (
    FoursquareProvider,
    GoogleProvider,
    OsmProvider,
    OvertureProvider,
)
from bench.places.queries import Query, load_queries, radius_m
from bench.places.scoring import FIELDS, Result
from pisa.connectors import osm

KEY_ENV = "PISA_BENCH_GOOGLE_API_KEY"
FORMAT = 1


def _places(results: list[Result]) -> list[dict[str, Any]]:
    return [{"id": r.provider_id, **{f: getattr(r, f) for f in FIELDS}} for r in results]


def _record(
    provider: str, query: Query, status: str, results: list[Result], reason: str | None = None
) -> dict[str, Any]:
    return {
        "provider": provider,
        "query_id": query.id,
        "status": status,
        "reason": reason,
        "place_ids": [r.provider_id for r in results],
        "answered": bool(results),
        "places": _places(results),
        "overlap": None,
        "completeness": scoring.completeness(results) if status == "ok" else None,
    }


def _summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for provider in dict.fromkeys(r["provider"] for r in records):
        mine = [r for r in records if r["provider"] == provider]
        ok = [r for r in mine if r["status"] == "ok"]
        if not ok:
            out[provider] = {"queries": 0, "status": mine[0]["status"], "reason": mine[0]["reason"]}
            continue
        recalls = [r["overlap"]["recall"] for r in ok if r["overlap"] and r["overlap"]["recall"] is not None]
        precisions = [
            r["overlap"]["precision"] for r in ok if r["overlap"] and r["overlap"]["precision"] is not None
        ]
        answered = [r for r in ok if r["answered"]]
        out[provider] = {
            "queries": len(ok),
            "answered": len(answered),
            "answered_rate": round(len(answered) / len(ok), 3),
            "overlap_recall": round(sum(recalls) / len(recalls), 3) if recalls else None,
            "overlap_precision": round(sum(precisions) / len(precisions), 3) if precisions else None,
            **{
                f: round(sum(r["completeness"][f] for r in answered) / len(answered), 3) if answered else None
                for f in (*FIELDS, "mean")
            },
        }
    return out


async def run_all(
    queries: list[Query], google: GoogleProvider, others: list[Any], radius: int
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for q in queries:
        try:
            reference: list[Result] | None = await google.search(q, q.centre, radius)
            records.append(_record("google", q, "ok", reference))
        except cost.OverBudget:
            raise
        except Exception as exc:  # the kind of failure, never its words
            reference = None
            records.append(_record("google", q, "error", [], type(exc).__name__))
        for provider in others:
            if provider.skip_reason:
                records.append(_record(provider.id, q, "skipped", [], provider.skip_reason))
                continue
            try:
                found = await provider.search(q, q.centre, radius)
            except Exception as exc:
                records.append(_record(provider.id, q, "error", [], type(exc).__name__))
                continue
            rec = _record(provider.id, q, "ok", found)
            if reference is not None:
                score = scoring.overlap(reference, found)
                rec["overlap"] = {
                    "of_google": score.of_google,
                    "of_provider": score.of_other,
                    "matched": len(score.pairs),
                    "pairs": [list(p) for p in score.pairs],
                    "recall": score.recall,
                    "precision": score.precision,
                }
            records.append(rec)
        reference = None  # Google's content is gone with the query
    return records


def _args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m bench.places", description=__doc__)
    p.add_argument("--out", type=Path, default=Path("places-bench-results.json"))
    p.add_argument(
        "--queries", type=Path, default=None, help="another query file (default: the checked-in one)"
    )
    p.add_argument(
        "--with-italian", action="store_true", help="also the Italian phrasing (42 queries, not 21)"
    )
    p.add_argument("--max-google-calls", type=int, default=cost.DEFAULT_MAX_GOOGLE_CALLS)
    p.add_argument("--dry-run", action="store_true", help="print the plan and its price, call nothing")
    p.add_argument(
        "--enable-foursquare", action="store_true", help="off until its terms are approved (D-185)"
    )
    return p.parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    args = _args(argv)
    env = os.environ if env is None else env
    queries = load_queries(args.queries, with_italian=args.with_italian)
    radius = radius_m(args.queries)
    plan = cost.plan(len(queries))  # one Google call a query: no paging
    print(plan.text())
    try:
        cost.check(plan.calls, args.max_google_calls)
    except cost.OverBudget as refusal:
        print(str(refusal), file=sys.stderr)
        return 2
    if args.dry_run:
        print(f"dry run: {len(queries)} queries, nothing called")
        return 0
    key = env.get(KEY_ENV, "")
    if not key:
        print(f"refused: set {KEY_ENV} (the operator's Google key)", file=sys.stderr)
        return 2

    async def go() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(transport=transport) as http:
            google = GoogleProvider(http, key, max_calls=args.max_google_calls)
            others = [OsmProvider(http), OvertureProvider(), FoursquareProvider(args.enable_foursquare)]
            try:
                return await run_all(queries, google, others, radius)
            finally:
                osm.reset()  # nothing kept from any provider

    records = asyncio.run(go())
    summary = _summary(records)
    out = {
        "format": FORMAT,
        "run": {
            "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "queries": len(queries),
            "google_calls": plan.calls,
            "google_list_price_usd": plan.usd,
        },
        "summary": summary,
        "records": records,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(out, indent=1) + "\n", encoding="utf-8")
    for provider, s in summary.items():
        print(provider, json.dumps(s))
    print(f"wrote {args.out} (place ids and scores only). Map data: (c) OpenStreetMap contributors, ODbL.")
    return 0
