"""Default-closed admission for optional Gemini calls, separate from run quotas.

No live adapter is installed. Enabling one requires reviewed project/key mapping,
prices and durable monthly accounting; an environment flag is not an approval.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import uuid

import security

CUTOFF_MICROUSD = 4_000_000  # $4, with integer accounting; not a provider invoice cap.
MAX_SNAPSHOT_AGE_SECONDS = 24 * 60 * 60
_admission = ContextVar("gemini_monthly_admission", default=None)


class SummaryPaused(security.RunBudgetExceeded):
    """Keep the article queued and existing content available; do not retry an API."""


def configured():
    return _admission.get() is not None


def require_ready():
    admission = _admission.get()
    if admission is None:
        raise SummaryPaused("Optional summaries await verified monthly cost admission")
    return admission


@contextmanager
def use(admission):
    """Bind a reviewed durable adapter. Used with synthetic adapters in offline tests.

    A future production adapter must cover all keys in the verified project, include
    existing and ambiguous commitments, reserve atomically before dispatch, and
    never discard a reservation on runner loss, timeout or month rollover. Local
    run counters or best-effort Actions caches do not satisfy this contract.
    """
    token = _admission.set(admission)
    try:
        yield
    finally:
        _admission.reset(token)


def _integer(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def _check(condition):
    if not condition:
        raise SummaryPaused("Optional summary cost could not be reserved")


def generate(client, *, model, contents, config):
    """Reserve the entire quoted worst-case charge before each provider attempt.

    The adapter's quote must cover prompt, system text, output/thinking and any
    other billable units. Reservations remain charged at their full upper bound
    until explicit provider reconciliation, including failures and retries.
    """
    admission = require_ready()
    now = datetime.now(timezone.utc)
    period = now.strftime("%Y-%m")
    _check(isinstance(contents, str) and isinstance(model, str) and bool(model))
    system = getattr(config, "system_instruction", "")
    output = getattr(config, "max_output_tokens", None)
    _check(isinstance(system, str) and type(output) is int and 1 <= output <= 8192)
    input_bytes = len(contents.encode("utf-8")) + len(system.encode("utf-8"))
    _check(input_bytes <= 4 * security.MAX_MODEL_INPUT_BYTES + 8192)
    identity = uuid.uuid4().hex
    try:
        quote = admission.quote(model=model, input_utf8_bytes=input_bytes,
                                max_output_tokens=output, period=period)
        _check(isinstance(quote, dict))
        _check(all(quote.get(flag) is True for flag in (
            "api_key_project_verified", "price_verified", "all_billable_units_bounded",
            "coverage_complete", "pending_and_ambiguous_included")))
        project, price = quote.get("project_id"), quote.get("price_revision")
        _check(isinstance(project, str) and bool(project) and isinstance(price, str) and bool(price))
        _check(quote.get("currency") == "USD" and quote.get("period") == period and quote.get("model") == model)
        observed = datetime.fromisoformat(quote["observed_at"].replace("Z", "+00:00"))
        _check(observed.tzinfo is not None and 0 <= (datetime.now(timezone.utc) - observed).total_seconds() <= MAX_SNAPSHOT_AGE_SECONDS)
        current, charge = quote.get("accounted_microusd"), quote.get("max_charge_microusd")
        _check(_integer(current) and _integer(charge) and current < CUTOFF_MICROUSD)
        _check(charge > 0 or quote.get("zero_cost_verified") is True)
        _check(current + charge <= CUTOFF_MICROUSD)
        receipt = admission.reserve(identity=identity, project_id=project, period=period,
            model=model, price_revision=price, max_charge_microusd=charge,
            cutoff_microusd=CUTOFF_MICROUSD)
        _check(isinstance(receipt, dict) and receipt.get("admitted") is True
               and receipt.get("durable") is True and receipt.get("atomic") is True)
        for key, value in {"identity": identity, "project_id": project, "period": period,
                           "model": model, "price_revision": price, "reserved_microusd": charge}.items():
            _check(receipt.get(key) == value)
        total = receipt.get("total_after_microusd")
        _check(_integer(total) and current + charge <= total <= CUTOFF_MICROUSD)
        # A quote/reservation that crosses a month boundary cannot authorize a
        # call in the new period. The ambiguous reservation is retained.
        _check(datetime.now(timezone.utc).strftime("%Y-%m") == period)
    except SummaryPaused:
        raise
    except Exception:
        # Adapter/provider identifiers and messages must not enter public logs.
        raise SummaryPaused("Optional summary cost visibility is unavailable") from None
    return client.models.generate_content(model=model, contents=contents, config=config)
