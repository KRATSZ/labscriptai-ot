"""Optional local visual-model hints for passive multi-view observations.

This adapter calls a caller-supplied local backend once per view, requires the
answers to agree, and returns an unknown result on disagreement, refusal,
timeout, or missing evidence. It has no network client and never turns a model
answer into height, material, contents, or an equipment action.

The backend can be a callable or an object with ``describe(image, ...)``. It
receives a contiguous uint8 BGR crop and may return a short string or a mapping
with a ``label``/``object`` field. This narrow interface keeps local ML
runtimes optional. An MLX, llama.cpp, or other local-runtime adapter can be
supplied without making the observation pipeline depend on it.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import inspect
import re
from typing import Any, Callable

import cv2 as cv
import numpy as np


VIEWS = ("top", "front", "side")
UNKNOWN = "未知"
_MIN_SIDE = 20
_MAX_LABEL_CHARS = 80
_REFUSAL = (
    "unknown", "uncertain", "not sure", "cannot", "can't", "unable",
    "no answer", "拒答", "无法", "不知道", "不确定", "看不清", "不能判断",
)
_PREFIX = re.compile(
    r"^(?:label|object|item|category|answer|物体|对象|类别|答案)\s*[:：-]\s*",
    re.IGNORECASE,
)


def _result(reason: str, *, model: str, views=(), label: str = UNKNOWN,
            consistent: bool | None = None, per_view=None) -> dict[str, Any]:
    """Build a JSON-safe, observation-only result."""
    return {
        "label": label if label else UNKNOWN,
        "views": [view for view in VIEWS if view in views],
        "reason": str(reason), "model": str(model), "consistent": consistent,
        "per_view": dict(per_view or {}), "guess_only": True,
        "height_mm": None, "material": None, "contents": None,
        "action_allowed": False,
    }


def _image(value: Any) -> np.ndarray | None:
    """Coerce one supported local image representation to uint8 BGR."""
    if value is None:
        return None
    try:
        if isinstance(value, str):
            image = cv.imread(value, cv.IMREAD_COLOR)
        elif isinstance(value, (bytes, bytearray)):
            image = cv.imdecode(np.frombuffer(bytes(value), np.uint8), cv.IMREAD_COLOR)
        else:
            image = np.asarray(value)
    except (TypeError, ValueError, OSError, cv.error):
        return None
    if not isinstance(image, np.ndarray) or image.dtype != np.uint8:
        return None
    if image.ndim == 2:
        image = cv.cvtColor(image, cv.COLOR_GRAY2BGR)
    if image.ndim != 3 or image.shape[2] != 3 or min(image.shape[:2]) < _MIN_SIDE:
        return None
    return np.ascontiguousarray(image)


def _crop(image: np.ndarray, box: Any) -> np.ndarray | None:
    """Crop a normalized ``x,y,width,height`` box, returning ``None`` if bad."""
    if box is None:
        return image
    try:
        values = np.asarray(box, dtype=float).reshape(-1)
    except (TypeError, ValueError):
        return None
    if values.shape != (4,) or not np.isfinite(values).all():
        return None
    x, y, width, height = values
    if x < 0 or y < 0 or width <= 0 or height <= 0 or x + width > 1 or y + height > 1:
        return None
    h, w = image.shape[:2]
    left, top = int(np.floor(x * w)), int(np.floor(y * h))
    right, bottom = int(np.ceil((x + width) * w)), int(np.ceil((y + height) * h))
    if right <= left or bottom <= top:
        return None
    crop = image[top:bottom, left:right]
    if min(crop.shape[:2]) < _MIN_SIDE:
        return None
    return np.ascontiguousarray(crop)


def _model_name(backend: Any, requested: str | None) -> str:
    if requested:
        return str(requested)[:120]
    for value in (getattr(backend, "model", None), getattr(backend, "name", None)):
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
    if callable(backend):
        return getattr(backend, "__name__", backend.__class__.__name__)[:120]
    return "none"


def _parse_answer(raw: Any) -> tuple[str | None, str]:
    """Extract one short category while rejecting refusals and verbose prose."""
    if isinstance(raw, Mapping):
        if raw.get("refused") is True or raw.get("abstain") is True:
            return None, "refused"
        value = next((raw.get(key) for key in ("label", "object", "category", "name")
                      if isinstance(raw.get(key), str)), None)
    elif isinstance(raw, str):
        value = raw
    else:
        return None, "invalid_answer"
    if not isinstance(value, str):
        return None, "no_label"
    text = value.strip().replace("\u0000", "")
    if "\n" in text or "\r" in text:
        return None, "verbose_answer"
    text = text.strip("`*# \t")
    text = _PREFIX.sub("", text).strip(" \t\"'`.,;:：。；")
    if len(text) > _MAX_LABEL_CHARS:
        return None, "verbose_answer"
    lowered = text.casefold()
    if not text or lowered in {"unknown", "n/a", "na", "none", "未知"}:
        return None, "refused"
    if any(word in lowered for word in _REFUSAL):
        return None, "refused"
    if any(mark in text for mark in ("http://", "https://")) or re.search(r"\d", text):
        return None, "verbose_answer"
    return text, "label"


def _call_backend(backend: Any, image: np.ndarray, *, view: str, prompt: str) -> Any:
    target: Callable[..., Any] = getattr(backend, "describe", backend)
    if not callable(target):
        raise TypeError("local visual backend is not callable")
    try:
        signature = inspect.signature(target)
    except (TypeError, ValueError):
        return target(image)
    kwargs: dict[str, Any] = {}
    parameters = signature.parameters
    if "view" in parameters or any(p.kind == p.VAR_KEYWORD for p in parameters.values()):
        kwargs["view"] = view
    if "prompt" in parameters or any(p.kind == p.VAR_KEYWORD for p in parameters.values()):
        kwargs["prompt"] = prompt
    return target(image, **kwargs)


class LocalVision:
    """Run an optional local visual model as a conservative identity hint."""

    prompt = (
        "Look at this one laboratory-workcell object crop. Return only one "
        "short object identity or generic category, at most 8 words. Do not "
        "state height, material, contents, brand, or an action. If unsure, "
        "return UNKNOWN. This is an observation hint only."
    )

    def __init__(self, backend: Any = None, *, model: str | None = None,
                 timeout_s: float = 3.0, min_views: int = 2) -> None:
        if timeout_s <= 0 or not np.isfinite(timeout_s):
            raise ValueError("timeout_s must be positive and finite")
        if isinstance(min_views, bool) or min_views < 2 or min_views > len(VIEWS):
            raise ValueError("min_views must be between 2 and 3")
        self.backend = backend
        self.model = _model_name(backend, model)
        self.timeout_s = float(timeout_s)
        self.min_views = int(min_views)

    @property
    def available(self) -> bool:
        """Whether a caller supplied a local backend."""
        return self.backend is not None and callable(getattr(self.backend, "describe", self.backend))

    def _one(self, image: np.ndarray, view: str) -> tuple[str | None, str]:
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="flex-local-vision")
        future = executor.submit(_call_backend, self.backend, image, view=view, prompt=self.prompt)
        try:
            return _parse_answer(future.result(timeout=self.timeout_s))
        except FutureTimeout:
            future.cancel()
            return None, "timeout"
        except Exception:
            return None, "backend_error"
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def suggest(self, images: Mapping[str, Any], boxes: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Return a conservative, multi-view object-category hint."""
        if not isinstance(images, Mapping):
            return _result("invalid_input", model=self.model)
        if not self.available:
            return _result("unavailable", model=self.model)
        boxes = boxes if isinstance(boxes, Mapping) else {}
        usable: dict[str, np.ndarray] = {}
        for view in VIEWS:
            if boxes and (view not in boxes or boxes[view] is None):
                continue
            if view not in images:
                continue
            image = _image(images[view])
            if image is None:
                continue
            crop = _crop(image, boxes.get(view))
            if crop is not None:
                usable[view] = crop
        if len(usable) < self.min_views:
            return _result("need_views", model=self.model, views=list(usable))
        answers: dict[str, str | None] = {}
        reasons: dict[str, str] = {}
        for view, image in usable.items():
            answers[view], reasons[view] = self._one(image, view)
        details = {view: {"label": answers[view] or UNKNOWN, "reason": reasons[view]}
                   for view in usable}
        labels = [label for label in answers.values() if label]
        if len(labels) != len(usable):
            reason = "refused" if all(not label for label in labels) else "ambiguous"
            if any(value == "timeout" for value in reasons.values()):
                reason = "timeout"
            return _result(reason, model=self.model, views=list(usable), consistent=False, per_view=details)
        keys = [re.sub(r"\s+", " ", label.casefold()).strip() for label in labels]
        if len(set(keys)) != 1:
            # Preserve the narrowest agreed class without inferring material
            # or purpose from only one view. Keep both raw names in the log.
            families = {
                "瓶子": {"瓶子", "透明瓶", "玻璃瓶", "塑料瓶", "试剂瓶", "水瓶", "bottle",
                       "clear bottle", "glass bottle", "plastic bottle", "water bottle"},
                "盒子": {"盒子", "塑料盒", "透明盒", "box", "plastic box", "clear box"},
                "杯子": {"杯子", "塑料杯", "玻璃杯", "cup", "plastic cup", "glass cup"},
            }
            # Remove only ordinary English appearance adjectives before
            # deciding the shared noun. Leave e.g. "bottle cap" distinct.
            nouns = {re.sub(r"^(?:(?:clear|transparent|small|large|red|blue|green|white|black|"
                            r"yellow|brown|gray|grey|plastic|glass|metal|metallic) +)+", "", key)
                     for key in keys}
            for label, allowed in families.items():
                if nouns <= allowed:
                    return _result("category_only", model=self.model, views=list(usable),
                                   label=label, consistent=True, per_view=details)
            return _result("conflict", model=self.model, views=list(usable), consistent=False, per_view=details)
        return _result("matched", model=self.model, views=list(usable), label=labels[0],
                       consistent=True, per_view=details)


__all__ = ["LocalVision", "UNKNOWN", "VIEWS"]
