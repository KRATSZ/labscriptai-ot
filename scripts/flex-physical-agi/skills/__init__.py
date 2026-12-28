"""Two-tier labware geometry and preflighted Flex skills. Local simulation only.

Minimal example with scripts/flex-physical-agi on the Python import path:

    from skills import TwoTierLabwareCatalog, SkillPlanRunner, SimBackend, simulation_frame

    catalog = TwoTierLabwareCatalog()
    plate = catalog.resolve_labware({"model": "96孔板", "slot": "C2"}, offset_mm=[3, 0, 0])
    backend = SimBackend(simulation_frame({"C2": plate}))
    runner = SkillPlanRunner()
    report = runner.run("扶正 C2 孔板，把 C2 孔板搬到 D2", backend)
    assert report["ok"] and backend.observe()["deck"]["C2"] is None

For pipetting, put tip_detection on the rack and volumes_ul keyed by well on
the plate. A vessel needs a current mouth, opening, bottom, level, uncertainty
and available volume. A learned shape alone cannot authorize aspiration.
Promotion takes a list of matched run records, e.g. {"source_mode": "sim",
"verdict": "matched", "run_id": "trial-1"}. Supply catalog_path for JSON storage.

Gao, Yuan et al. Autonomous Liquid-handling Robotics Scripting for Accessible
and Responsible Protein Engineering. bioRxiv (2025), DOI 10.1101/2025.09.30.679666.
"""
from .labware_catalog import TwoTierLabwareCatalog
from .lab_skills import FlexSkillLibrary, SkillPlanRunner, SimBackend, simulation_frame

__all__ = ["TwoTierLabwareCatalog", "FlexSkillLibrary", "SkillPlanRunner", "SimBackend", "simulation_frame"]
