"""Archive identity checks shared by the coordinator and the in-memory worker.

No site discovery here. The worker has no checkout or site configuration.
"""

if __package__:
    from . import general_pressure_model as general, m1_pressure
else:
    import general_pressure_model as general
    import m1_pressure


_SOURCES = {
    "m1_plan": ("m1_run_id", "M1 plan"),
    "m1_profile": ("m1_run_id", "M1 calibration"),
    "m2_profile": ("m2_run_id", "M2 calibration"),
    "m3_calibration": ("m3_run_id", "M3 calibration"),
}


def check(site, key, data, *, error=ValueError):
    """Bind a source archive before any relabelling, bundling or classification."""
    if key == "general_pressure_model":
        # The multi-volume fit combines M1, G1 and its own calibration run.
        ids = data.get("run_ids") if isinstance(data, dict) else None
        if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
            raise error("general pressure calibration missing source identities")
        sources = (site.get("m1_run_id"), site.get("g1_run_id"), data.get("calibration_id"))
        if (data.get("model") != general.MODEL or not all(isinstance(i, str) and i for i in sources)
                or len(set(sources)) != 3
                or len(set(ids)) != len(ids) or not set(sources).issubset(ids)):
            raise error("general pressure calibration M1/G1 identity mismatch")
        return data

    run_key, label = _SOURCES[key]
    expected = site.get(run_key)
    if (not isinstance(expected, str) or not expected
            or not isinstance(data, dict) or data.get("run_id") != expected):
        raise error(f"{label} identity mismatch")
    if key == "m1_profile" and "holdout" in data:
        holdout = data["holdout"]
        if (not isinstance(holdout, dict) or not site.get("m1_holdout_run_id")
                or holdout.get("run_id") != site["m1_holdout_run_id"]):
            raise error("M1 calibration holdout identity mismatch")
    if key == "m3_calibration":
        for name in ("visibility_review", "closure"):
            if name in data and (not isinstance(data[name], dict) or data[name].get("run_id") != expected):
                raise error("M3 calibration review identity mismatch")
        review = data.get("visibility_review")
        if review is not None and review.get("initial_run_id") != data.get("initial_run_id"):
            raise error("M3 calibration initial run identity mismatch")
        # A resumed M3 run keeps the first point from the initial run.
        rows = data.get("rows", [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise error("M3 calibration invalid point identities")
        for row in rows:
            source = data.get("initial_run_id") if row.get("id") == "p01" else None
            if row.get("run_id") != (source or expected):
                raise error("M3 calibration point identity mismatch")
    return data


def check_pressure(site, profile):
    general_model = isinstance(profile, dict) and profile.get("model") == general.MODEL
    return check(site, "general_pressure_model" if general_model else "m1_profile", profile)


def m1_calibration_id(site):
    return m1_pressure.MODEL + "/" + site["m1_run_id"]


def check_bundle(site, config):
    """Check both sides of the pipe. Forward only IDs needed by this payload."""
    keys = []
    profile = config.get("profile")
    if profile is not None:
        check_pressure(site, profile)
        keys.append("m1_run_id")
        if profile.get("model") == general.MODEL:
            keys.append("g1_run_id")
        elif "holdout" in profile:
            keys.append("m1_holdout_run_id")
    if config.get("lid_profile") is not None:
        check(site, "m2_profile", config["lid_profile"])
        keys.append("m2_run_id")
    if config.get("handeye") is not None:
        check(site, "m3_calibration", config["handeye"])
        keys.append("m3_run_id")
    return {key: site[key] for key in keys}
