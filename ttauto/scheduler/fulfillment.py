"""Report actual generation and current READY gaps, not attempted work."""


def fulfillment_summary(completion, requested_types):
    """Use the persisted counter snapshot; READY is not a release receipt."""
    result = {}
    for kind in requested_types:
        row = completion[kind]
        target = row["target"]
        generated = row["done"]
        ready = row["publishable"]
        result[kind] = {
            "target": target,
            "generated": generated,
            "ready_now": ready,
            "generation_shortfall": max(0, target - generated),
            "ready_now_shortfall": max(0, target - ready),
        }
    return result


def fulfillment_actions(summary):
    """Describe gaps without instructing a retry or extra paid generation."""
    actions = []
    for field, label in (("generation_shortfall", "生成缺额"),
                         ("ready_now_shortfall", "当前READY草稿缺额")):
        gaps = [f"{kind} {row[field]}" for kind, row in summary.items() if row[field] > 0]
        if gaps:
            actions.append(label + "：" + "，".join(gaps) + "。先排查原因，不自动增加调用预算。")
    return actions
