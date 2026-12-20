"""Resolve scheduler attempt limits without allowing a per-run override to raise them."""


def effective_run_limit(configured: int, requested: int | None = None) -> int:
    """Use the configured cap unless the caller requests a lower nonnegative cap."""
    if type(configured) is not int or configured < 0:
        raise ValueError("invalid configured run limit")
    if requested is None:
        return configured
    if type(requested) is not int or requested < 0:
        raise ValueError("invalid requested run limit")
    return min(configured, requested)
