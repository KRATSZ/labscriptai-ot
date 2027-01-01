"""Offline analytical-balance interchange. Input grams and g/mL, output µL."""
import csv
from dataclasses import asdict, dataclass, fields
import json
from pathlib import Path
from statistics import fmean, stdev

from verify import finite
from . import require


@dataclass(frozen=True)
class Weighing:
    tare_g: float
    final_g: float
    density_g_ml: float
    target_ul: float

    def __post_init__(self):
        require(all(finite(v) for v in asdict(self).values()) and self.final_g >= self.tare_g >= 0
                and self.density_g_ml > 0 and self.target_ul > 0, "invalid balance reading")
        require(finite(self.volume_ul) and finite(self.error_pct), "measurement overflow")

    @property
    def mass_g(self):
        return self.final_g - self.tare_g

    @property
    def volume_ul(self):
        return self.mass_g * 1000 / self.density_g_ml

    @property
    def error_pct(self):
        return 100 * (self.volume_ul - self.target_ul) / self.target_ul


def evaluate(readings, *, max_error_pct, max_cv_pct):
    """One liquid and setpoint per series. Report signed bias and sample CV."""
    rows = list(readings)
    require(rows and len({(r.target_ul, r.density_g_ml) for r in rows}) == 1, "mixed or empty series")
    require(all(finite(v) and v >= 0 for v in (max_error_pct, max_cv_pct)), "invalid tolerances")
    volumes = [r.volume_ul for r in rows]
    mean = fmean(volumes)
    bias = fmean(r.error_pct for r in rows)
    cv = 100 * stdev(volumes) / mean if len(rows) > 1 and mean > 0 else None
    accuracy = abs(bias) <= max_error_pct
    repeatable = None if cv is None else cv <= max_cv_pct
    verdict = "FAIL" if not accuracy or repeatable is False else "UNKNOWN" if cv is None else "PASS"
    return dict(n=len(rows), mean_ul=mean, relative_error_pct=bias, cv_pct=cv, accuracy_ok=accuracy,
                repeatability_ok=repeatable, verdict=verdict)


def export_readings(path, readings):
    path = Path(path)
    data = [asdict(r) for r in readings]
    require(path.suffix in (".json", ".csv"), "expected JSON or CSV")
    with path.open("x", newline="", encoding="utf-8") as stream:
        if path.suffix == ".json":
            json.dump(data, stream, allow_nan=False)
        else:
            writer = csv.DictWriter(stream, fieldnames=[f.name for f in fields(Weighing)])
            writer.writeheader()
            writer.writerows(data)


def import_readings(path):
    path = Path(path)
    with path.open(newline="", encoding="utf-8-sig") as stream:
        if path.suffix == ".json":
            return [Weighing(**row) for row in json.load(stream)]
        require(path.suffix == ".csv", "expected JSON or CSV")
        reader = csv.DictReader(stream)
        require(reader.fieldnames == [f.name for f in fields(Weighing)], "unexpected balance fields")
        return [Weighing(**{k: float(v) for k, v in row.items()}) for row in reader]
