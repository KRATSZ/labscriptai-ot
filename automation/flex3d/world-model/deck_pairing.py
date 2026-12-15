"""Optional camera-side selection. Transmit the original clock labels unchanged."""


def select_group(buffers, offsets, limit=50):
    """Newest usable top frame paired with close samples in all other views.

    Rows start with the raw capture time in milliseconds. Buffers are ordered
    by capture time. The caller owns expiry, consumption and partial fallback.
    """
    if not buffers.get("top") or not all(buffers.values()):
        return {}
    for anchor in reversed(buffers["top"]):
        if anchor[0] < 0:
            continue
        t = anchor[0] - offsets["top"]
        selected = {"top": anchor}
        for key, rows in buffers.items():
            if key != "top":
                choices = (row for row in rows if row[0] >= 0)
                nearest = min(choices, key=lambda r: abs(r[0] - offsets[key] - t), default=None)
                if nearest is None:
                    return {}
                selected[key] = nearest
        stamps = [row[0] - offsets[key] for key, row in selected.items()]
        if max(stamps) - min(stamps) <= limit:
            return selected
    return {}
