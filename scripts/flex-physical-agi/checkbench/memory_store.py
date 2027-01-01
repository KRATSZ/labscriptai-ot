"""One local file per arm, liquid batch, settings and site. Single-writer snapshots."""
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from verify import finite
from . import canonical, load, require
from .vision_bridge import Memory, envelope


def _parameters(flow, delay):
    require(finite(flow) and flow > 0 and finite(delay) and delay >= 0, "invalid liquid parameters")
    return flow, delay


class PersistentMemory(Memory):
    """Reuse the two-view identity checks. Persist heights, reconstruct occupancy on load."""

    def __init__(self, path):
        super().__init__()
        self.path = Path(path)
        self.liquids = {}
        if self.path.exists():
            data = load(self.path)
            self.entries = {k: envelope(h) for k, h in data["objects"].items()}
            self.liquids = {k: _parameters(*v) for k, v in data["liquids"].items()}

    def _save(self):
        data = dict(objects={k: item["height_mm"] for k, item in self.entries.items()},
                    liquids=self.liquids)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp:
            try:
                tmp.write(canonical(data))
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    def confirm(self, obs, confirmation):
        before = self.entries.copy()
        item = super().confirm(obs, confirmation)
        try:
            self._save()
        except OSError:
            self.entries = before
            raise
        return item

    def recall_liquid(self, liquid):
        return self.liquids.get(liquid)

    def confirm_liquid(self, liquid, flow_ul_s, delay_s):
        require(isinstance(liquid, str) and liquid.strip(), "missing liquid identity")
        previous = self.liquids.copy()
        self.liquids[liquid] = _parameters(flow_ul_s, delay_s)
        try:
            self._save()
        except OSError:
            self.liquids = previous
            raise
        return self.liquids[liquid]

    def invalidate_liquid(self, liquid):
        if self.liquids.pop(liquid, None) is not None:
            self._save()
