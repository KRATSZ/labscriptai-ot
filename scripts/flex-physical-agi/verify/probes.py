"""Select advice only. No callable here executes a probe."""

from . import finite

STOP = "stop_and_call"


def eligible_probes(card, verdict, budget_ms=None):
    """Return safe option IDs in cost order. Receipts preview the menu without a budget."""
    state = getattr(verdict, "verdict", verdict)
    if isinstance(state, dict):
        state = state.get("verdict")
    if state not in ("UNKNOWN", "FAIL") or not isinstance(card, dict):
        return []
    if getattr(verdict, "card_id", card.get("id")) != card.get("id"):
        return []
    if hasattr(verdict, "source_mode") and verdict.source_mode is None:
        return []
    kind = card.get("reversibility")
    if kind not in ("irreversible", "reversible"):
        return []
    options = card.get("probe_options")
    if not isinstance(options, list):
        return []
    eligible = []
    for option in options:
        if not isinstance(option, dict):
            continue
        allowed = option.get("allowed_for")
        if isinstance(allowed, str):
            allowed = [allowed]
        if not isinstance(allowed, list) or state not in allowed:
            continue
        name, cost = option.get("id"), option.get("cost_ms")
        if not isinstance(name, str) or not name.strip() or not finite(cost) or cost < 0:
            continue
        if budget_ms is not None and cost > budget_ms:
            continue
        if option.get("read_only") is True or (
            kind == "reversible" and option.get("reversible") is True and option.get("read_only") is False
        ):
            eligible.append((cost, name))
    return [name for _, name in sorted(eligible)]


def choose_probe(card, verdict, budget_ms):
    """Return a probe ID, or the stop marker when no bounded option is available."""
    if not finite(budget_ms) or budget_ms <= 0:
        return STOP
    choices = eligible_probes(card, verdict, budget_ms)
    return choices[0] if choices else STOP
