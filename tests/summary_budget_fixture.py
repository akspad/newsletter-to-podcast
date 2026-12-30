"""In-memory synthetic accounting for offline provider tests; never a live adapter."""
from contextlib import contextmanager
from datetime import datetime, timezone
import threading

import summary_budget


class SyntheticAdmission:
    def __init__(self, *, current=0, charge=1000, overrides=None):
        self.current = current
        self.charge = charge  # Arbitrary fixture microdollars, not vendor pricing.
        self.overrides = overrides or {}
        self.lock = threading.Lock()
        self.reservations = []

    def quote(self, *, model, input_utf8_bytes, max_output_tokens, period):
        with self.lock:
            return {"project_id": "synthetic-project", "model": model, "period": period,
                "price_revision": "synthetic-price", "currency": "USD",
                "api_key_project_verified": True, "price_verified": True,
                "all_billable_units_bounded": True, "coverage_complete": True,
                "pending_and_ambiguous_included": True,
                "observed_at": datetime.now(timezone.utc).isoformat(),
                "accounted_microusd": self.current, "max_charge_microusd": self.charge,
                **self.overrides}

    def reserve(self, **request):
        with self.lock:
            amount = request["max_charge_microusd"]
            if self.current + amount > request["cutoff_microusd"]:
                return {"admitted": False}
            self.current += amount
            self.reservations.append(request)
            return {key: request[key] for key in ("identity", "project_id", "period", "model", "price_revision")} | {
                "admitted": True, "durable": True, "atomic": True,
                "reserved_microusd": amount, "total_after_microusd": self.current}


@contextmanager
def approved_summary_budget():
    with summary_budget.use(SyntheticAdmission()) as value:
        yield value
