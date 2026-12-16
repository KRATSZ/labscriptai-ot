# Flex recording review

Review one recorded moment across cameras, estimates of deck objects, pressure and CAN log times. The viewer runs on loopback, reads only selected local recordings and has no device controls. Each input is a separate session. No data or machine settings are bundled.

## Capture and open

Use Python 3.12. From the repository root, install the [pressure diagnostic](../flex_pressure/README.md) dependencies into an isolated environment. On the reserved Windows capture host, the opt-in command for a minute of pressure and camera images is

```sh
python automation/flex_pressure/acquire.py --capture --seconds 60 --cameras PROFILE.json --save-frames
```

The instrument must remain idle. Keep the folder private because all three views are saved, including pre-roll and post-roll. For offline review use the directory printed by the capture command. No robot connection is needed for the following steps.

```sh
python automation/flex_recorder/replay.py SESSION_DIRECTORY
```

Open [local review](http://127.0.0.1:8937/). Pass more directories or a command summary file to enable switching. Use the printed URL if overriding the port. Stop with Ctrl+C. Reload the page after restarting. Invalid recordings are skipped with an error in the terminal.

- A pressure folder requires `pressure.jsonl`. Optional `can.json`, `paired.json` and `frames/` enable ordered response comparison, clock matching and image playback. A timestamp alone never supplies an image.
- A [PR #15](https://github.com/KRATSZ/labscriptai-ot/pull/15) folder contains `observations.jsonl` and images named `00000-top.jpg`, `00000-side.jpg`, `00000-front.jpg`, etc. Pass `--model EXPORT_DIRECTORY` for the [PR #14](https://github.com/KRATSZ/labscriptai-ot/pull/14) cutaway with WebGL 2. Use a matching trusted export with scene, view, analysis, parts, catalog and flex_assets. The static modules, lid and tip contents are references. Only recognized array estimates and available measured surfaces update.
- A `windows.json` file has a UTC epoch start in seconds and a list of windows, each containing relative start and end seconds and a map of CAN message counts. These recorded totals do not locate individual messages within the window.

## Optional visual inference for a camera and pressure session

Use the vision environment and a compatible PR #15 checkout and calibrated configuration. The observation command loads Python from that checkout. Use trusted local paths only.

```sh
python automation/flex_recorder/observe.py SESSION --world-model PR15_WORLD_MODEL_DIR --config CALIBRATED_CONFIG --output INFERRED.jsonl
python automation/flex_recorder/replay.py SESSION --inferred SESSION INFERRED.jsonl --model PR14_EXPORT
```

If a small camera rotation invalidates registration, `--stationary` accepts a JSON object containing fixed reference rectangles per view (`top`, `side`, `front`). Each rectangle is [left, top, right, bottom] in calibration image pixels. Exclude movable objects. The optional fit tests withheld features. Recalibrate when the camera has translated or alignment fails. This check cannot verify physical dimensions or an object's identity. Each inferred row must match the original group index and all three raw time tags. Missing observations remain unknown.

The export keeps direct detections (`inferred_objects`, including multi-view angle refinement) separate from visually verified stationary estimates (`continued_objects`). A stationary estimate has zero newly measured centers and includes its age and supporting views. Track change events use both lists. Older recordings may lack the second list.

To reproduce a stationary regression, verify the initial grid inventory visually and select a recording with no handling. From this directory, run `FLEX_STATIC_SESSION=/path/to/session FLEX_STATIC_INFERRED=/path/to/INFERRED.jsonl python -m unittest test_timeline.TestStaticRecording`. It requires direct detections with the same IDs, slots and model names in every group. The test checks consistency only.

Live camera recordings can restart tracking after a stream failure. The replay marks each restart, clears old poses and treats the new IDs separately. If a recording starts mid-track or skips a source packet, estimates without a recorded anchor are hidden and exported as `unverified_track_ids`. Direct detections and images remain available.

## Inspect and export

Play, scrub, step with the arrow keys, zoom the pressure graph to two seconds or jump to events. Recorded intervals of at least 500 ms without camera updates are shown as gaps. The nearest pressure reading is available within 50 ms of the cursor. Its difference from the displayed top frame can be larger than the gap from that frame to its nearest read. Both differences use signed milliseconds. Clock bounds assume a stable offset and exclude sensor conversion and exposure delays.

**Export moment** saves one JSON observation. **Export timeline** saves JSONL at distinct frame, read and event start times. Each row carries recording identity, relative milliseconds, available UTC reference, image filenames, pressure read boundaries (UTC nanosecond strings), matched CAN log time (relative ms), available track evidence and unknowns. The camera estimates use PR #15 deck millimeters and degrees. Do not treat repeated values at nearby cursor positions as extra sensor samples or use inferred poses as control inputs.

## World state and private Dataset v0.1

From this directory, use a new output path outside the source recordings. The optional inference argument binds one camera session to its saved observations. Omit it when they are unavailable.

```sh
python dataset.py build --output DATASET --inferred SESSION INFERRED.jsonl SESSION VISION_FOLDER windows.json
python dataset.py verify DATASET
python world.py DATASET/session-001/states.jsonl --source recording
python world.py GAME_EXPORT.jsonl --source simulation
```

The [shared schema](world.schema.json) describes one read-only snapshot per aligned camera time. Use the Python reader for stream order, unique IDs and source checks. Treat event text as inert data. Coordinates describe the estimated top center in deck millimeters. Height can come from the model. Use session, tracking epoch and object ID together. Missing tracks do not confirm removal. An unobserved frame cannot establish an empty deck. Simulation truth stays separate from recorded observations and player inputs.

The manifest lists hashes, counts, source clocks and overlap groups. Individual folders keep frame evidence (including unaligned buffers), images, pressure reads, events and states. An action summary alone yields no camera states. Keep sessions with the same `split_group` together, exclude secondary entries in `overlaps.jsonl` from scoring, and review for near-duplicates before splitting. The index detects exact vision repeats with equal source time, sequence and three image digests. Verification checks internal consistency against the manifest. Keep the original inputs for independent checks. The package is private and unlabeled.

### Native rack recording and review

Use a trusted [PR #15](https://github.com/KRATSZ/labscriptai-ot/pull/15) world-model directory, its calibrated profile and model export, the vision dependencies, and CPU PyTorch. Supply the local [OT2Eye model_tip checkpoint](https://github.com/bioinfo-tsukuba/ot2eye/tree/main/model/model_tip/weights). The reader checks the SHA-256 pinned in `tip_detector.py` before reading the tensor storage. No weights or field images are distributed here.

From this directory, replay a folder containing `frames.jsonl` (integer index and corrected three-view times in ms) and original numbered top, side and front JPEGs. This path makes no camera requests.

```sh
python tip_capture.py NEW_PRIVATE_FOLDER --world-model PR15_WORLD_MODEL_DIR --config CALIBRATED_CONFIG --weights LOCAL_MODEL_TIP.pt --replay RAW_TRIPLETS
```

For a reserved camera-only session, replace `--replay RAW_TRIPLETS` with `--live-seconds 120`. This requests frames from the local measurement service on port 8927 and can occupy cameras. The dedicated recorder targets ten samples per second. The regular viewer keeps its own cadence. The recorder distinguishes synchronized pairs, selected samples and published frames. It cannot account for frames lost before camera pairing.

Open `index.html` beside `tips.jsonl`, `source.json` and `crops/`. Each PNG preserves the decoded top JPEG pixels before rectification or thumbnail scaling. The 384 × 288 detector input is created separately. Use the source digest, capture times and crop origin to audit the corresponding image. Keep all recordings private.

- Only directly matched tip racks with an unambiguous catalog definition and a supported 8 × 12 grid are eligible. A completely unsupported outer edge can invalidate the grid, including on an actual partially empty rack.
- A position needs four agreeing votes including the latest in a five-sample window. Visibility loss, reacquisition, a jump in projected position, a missing selected sample or a tracking restart clears evidence. The initial window takes about 0.4 s at ten samples per second, plus processing.
- The ring and dark labels describe image features. All physical tip occupancy, usage history and A1 orientation remain unknown. Low resolution, shadows and hand occlusion may suppress or mislead observations. No automatic changes to the world inventory are made.

### Optional static rack inspection

With the same calibrated observation environment and fixed-reference rectangles used for the recording, select slots containing stationary 8 × 12 grids with 9 mm spacing.

```sh
python tip_evidence.py SESSION INFERRED.jsonl NEW_REPORT_DIR --world-model PR15_WORLD_MODEL_DIR --config CALIBRATED_CONFIG --stationary "$REGIONS_JSON" --slots B2 C3
```

Open `index.html` to compare the two views. The exploratory color threshold flags persistent visual differences. Physical occupancy, prior usage and the A1 corner remain unknown. There is no automatic conversion to labels. In the world schema, `tips: null` and unlisted wells mean unknown.

## Offline checks from the repository root

```sh
python -m unittest discover -s automation/flex_pressure
python -m unittest discover -s automation/flex_recorder
node --test automation/flex_recorder/test_state.mjs
```

[Research Citation License](../../LICENSE) · Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.” bioRxiv, 2025. [DOI 10.1101/2025.09.30.679666](https://doi.org/10.1101/2025.09.30.679666).
