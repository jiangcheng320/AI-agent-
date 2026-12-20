"""Offline adapter exercise: unresolved charge is durable before callback invocation."""
from .spend_budget import reserve_dispatch


def run_offline_attempt(path, account_id, envelope_id, attempt_id, provider, bound_fen,
                        callback, *, authorized=False):
    """Invoke a trusted, offline test adapter once; never infer billing from its result.

    The caller must supply an offline callback. This is not a network sandbox or
    user payment authorization. A separately reconciled bill is needed even
    after success. Exceptions propagate without releasing the charge hold.
    """
    if not callable(callback):
        raise ValueError("offline callback required")
    admission = reserve_dispatch(path, account_id, envelope_id, attempt_id, provider,
                                 bound_fen, authorized=authorized)
    value = callback()
    return {"attempt_id": attempt_id, "adapter_result": value,
            "admission_snapshot": admission, "billing_reconciled_by_adapter": False,
            "payment_authorized": False}
