# Flex visual world model

This is an observation-only viewer. It consumes a separate model export and calibrated camera images. Fixed modules can be layout references. An inferred match, a manually selected mesh or an apparent empty area must never be used as robot state.

## Add a compatible object

1. Copy its Opentrons definition JSON into `EXPORT/definitions/` and restart the viewer. Definitions in the exported analysis are also indexed. The key is `parameters.loadName`. Conflicting definitions fail at startup.
2. A matching exported body supplies the precise mesh and may supply a dominant colour. Without a body the viewer marks an approximate extrusion with ≈. Optional `EXPORT/catalog.json` can provide appearance data, for example `{"appearance":{"sample_key":{"rgb":[0.7,0.1,0.2],"label":"Sample"}}}`. RGB values range from 0 to 1. No reference photograph or per-item detector is required.
3. Select a visible track to compare compatible meshes. In live mode the confirmation button records a local example in `EXPORT/confirmations.jsonl`. A track confirmation expires on loss or conflicting evidence. Two consistent chromatic observations at distinct times can supply a missing hue at the next launch.

The current front end looks for 12×8 grids on 9 mm spacing and 6×4 grids on 18 mm spacing. It can test candidate rack heights against multiple views. A definition-derived height is a hypothesis, not measured depth. Similar-looking variants can remain unresolved. Additional distinct rack sizes increase computation. Unknown changes outside these families may only yield sparse points. The grid angle is modulo 180°. Contents and individual tips are unverified.

## Discover and follow changes without a name

Supply a registered `references.default` photo set. Stereo matching searches the deck even between slots. A patch requires an appearance change at the same measured points in the top view and another aligned view. Bright cyan samples show the measured portion of the change. Its reported location describes the visible extent. Existing objects already present in the reference may have no change signal.

By default, nearby points form groups. To also split or join groups by top-view masks, install Ultralytics in an isolated environment and add `"fastsam":{"weights":"models/FastSAM-s.pt","device":"cpu"}` to the config. Use a trusted local checkpoint. The adapter was exercised with Ultralytics 8.4.230 on MPS. Review the upstream [FastSAM package and licensing](https://github.com/ultralytics/ultralytics) before redistribution. No weights or photos are bundled. A mask alone never creates geometry or identifies a model.

Numbers denote short tracks. A first patch or a return after loss is provisional. Unseen tracks disappear immediately. A unique match can recover a stable number within four seconds, with no motion filled in during a gap. Competing matches may remain unresolved. Manual model confirmations expire on loss.

The timing gate still checks all three streams. The top and one other aligned camera are required for spatial evidence. A supporting view that fails registration is omitted from reconstruction. Set `"excluded_views":["side"]` or `["front"]` to keep a displaced camera out until alignment has been independently verified. Raw previews remain available. A two-view result cannot confirm removal.

## Reproduce locally

Run commands here with Python 3.12, NumPy, SciPy and OpenCV with ChArUco support. The optional export step uses the model checkout's own Python dependencies. Use trusted local files. No capture service is required for the first two commands.

```sh
python deck_export.py MODEL_CHECKOUT ARCHIVED_ANALYSIS.json EXPORT
python deck_live.py config.json --snapshot PHOTOS --output review.html
python deck_live.py config.json
```

Export to a fresh folder. The snapshot directory has top.jpg, side.jpg and front.jpg at calibrated resolutions. A snapshot has no verified timing. Compare the same inputs before and after enrollment using distinct output names. Keep generated HTML private as it embeds the camera images.

Minimal config with paths relative to the file

```json
{"profile":"calibration.json","export":"EXPORT"}
```

The profile needs cameras, board_mm and offset_ms from calibration. For live use add device_names keyed by top, side and front. Pin the export using the optional config field revision. Optional anchors and references.default point to fixed-feature and background photo directories. Mark only surveyed empty background slots in the empty list. The local calibration and capture service are separate from this repo.

Open http://127.0.0.1:8928/ and select connect. The bridge reads JPEGs from 127.0.0.1:8927/frame/{top,side,front} with X-View local and X-Seq / X-Wait for polling. Response headers include X-Device, X-Seq, X-Capture and X-Age in milliseconds for timing. A sender may use deck_pairing.select_group on queues of tuples starting with raw capture milliseconds, using the same offset_ms as the receiver. Always transmit raw timestamps. The receiver checks the corrected span again and rejects groups wider than 50 ms.

### Optional full-resolution transport

The separate local camera bridge may import the functions in `deck_transport.py`. Use one reference dictionary per stream session on each end. For each synchronized exposure, send the encoding tag, camera key and bytes from `encode_delta`. Deliver each independent picture (I) before the residuals (Z) that depend on it. Always use ordered reliable delivery and reset both dictionaries on reconnect. Decode each exposure with `decode_delta` before serving it as JPEG. A residual does not depend on the previous residual. High-change scenes and periodic key pictures can still saturate the connection. Camera timestamp spread and time since local arrival do not measure glass-to-glass latency.

## Checks

From the sibling tests directory run `python -m unittest test_deck_catalog test_catalog_rim test_deck_pairing test_deck_sync test_deck_twin test_deck_discovery test_deck_association test_deck_stereo test_deck_transport`.

The optional 2D audit uses local Ultralytics weights, PyYAML and a manifest mapping each image basename to its SHA-256. Freeze the catalog, code and images before prediction. Save the printed digest before scoring. This checks proposal boxes and colour cues on historical images, independently of the live 3D path.

```sh
python deck_holdout.py predict EXPORT IMAGES WEIGHTS.pt manifest.json predictions.json
python deck_holdout.py score predictions.json LABELS data.yaml
```

Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.” bioRxiv, 2025. DOI 10.1101/2025.09.30.679666
