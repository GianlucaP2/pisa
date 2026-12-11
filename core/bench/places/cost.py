"""The cost guard: what a run plans to spend on Google, at list price, and the refusal over the maximum.
The EUR 20 a month cap is the owner's billing alert in Google Cloud; this only keeps a run small and said."""

from dataclasses import dataclass

DEFAULT_MAX_GOOGLE_CALLS = 100

# Places API (New) Text Search, list price per call in USD and the free calls a month (checked 10 Dec 2026;
# re-read the price list before relying on it). A call is billed at the dearest field it asks for.
PRICE_PRO = 0.032  # 5,000 free a month
PRICE_ENTERPRISE = 0.035  # 1,000 free a month: the benchmark's mask (hours, phone, website, rating count)
PRICE_ENTERPRISE_ATMOSPHERE = 0.040  # 1,000 free a month
SKU = "Text Search Enterprise"
SKU_PRICE = PRICE_ENTERPRISE
SKU_FREE_PER_MONTH = 1_000


class OverBudget(RuntimeError):
    """More Google calls than the run was allowed."""


@dataclass(frozen=True)
class Plan:
    calls: int

    @property
    def usd(self) -> float:
        return round(self.calls * SKU_PRICE, 4)

    def text(self) -> str:
        return (
            f"planned Google calls: {self.calls} x {SKU} at ${SKU_PRICE:.3f} list price = ${self.usd:.2f} "
            f"(the first {SKU_FREE_PER_MONTH:,} calls a month on this SKU are free)"
        )


def plan(calls: int) -> Plan:
    return Plan(calls)


def check(calls: int, max_calls: int) -> None:
    if calls > max_calls:
        raise OverBudget(f"refused: {calls} planned Google calls is over --max-google-calls {max_calls}")
