# Flex model review

The plugin exports meshes in metres, with body-local poses and the IDs used by the playback timeline. Each geometry has a name, a body name and a material name in `view.json`. The browser reads the exported geometry. A Blender importer or a camera replay can bind moving parts to those same bodies. Resolve names against each export. Numeric IDs and generated labware prefixes depend on the loaded deck. Use the matching analysis to identify a particular plate across different protocols.

## Geometry sources

| Source | Use in this model |
| --- | --- |
| [Opentrons Labware Library](https://labware.opentrons.com/) and [definition format](https://docs.opentrons.com/flex/labware/definitions/) | Use the definition selected by the analysis for well centres, tip length and rack dimensions. Official Flex racks have distinct filtered and unfiltered load names. |
| [Local PE definitions](../automation/labware/pe_tiprack_config.json) | The PE-50A-1-TS and PE-200A-1-TS use project-supplied dimensions and overlap values. Identical nominal volume or tip length is insufficient to identify their rack or mounted appearance. |
| [Supplier catalogue listing both PE part numbers](https://www.bio-equip.com/otherproduct29143_2420.html) | Additional identification reference. PE rack colour, lip thickness and profile details remain schematic. |
| [Official Flex tip-rack guide](https://docs.opentrons.com/flex/labware/types/#tip-racks) | The rack colours are green for 20 µL, magenta for 50 µL, yellow for 200 µL and blue for 1000 µL. The black base is reusable. |
| [Official Flex product demos](https://opentrons.com/products/opentrons-flex-robot) | Visual reference for the enclosure, rails and instrument interfaces. |
| [Upstream geometry tree inspected](https://github.com/Opentrons/opentrons/tree/a5c0b893399fc93b95f19c41086d0f14b94e9d2a/shared-data/pipette/definitions/2/geometry) | All 13 pipette glTF files at this revision were empty placeholders. The asset search did not identify a complete Flex mechanical assembly with downloadable, redistributable geometry. |
| [Editable module assets and provenance](../automation/flex3d/cad/flex/modules/detailed/README.md) | Project-authored module meshes and joint groups. Fine surface profiles, reflections and small fixtures are visual approximations. |

## Inspect the result

From `automation/flex3d`, run the installed Flex Python with `-m sim.web_player --protocol tests/fixtures/flex_model_inspection.py` and open the printed URL. The dry inspection fixture opens the thermocycler, picks up one tip and discards it at A3, then carries the empty plate to the thermocycler. Pick the machine view to orbit the enclosure or the deck view to inspect the tips.

![Three fixed views before and after the Flex model update](assets/flex-model/comparison.jpg)

The A3 waste bin has a rolled lip. The thermocycler lid carries the silver hinge cover and heated pad together. The Heater-Shaker has independently moving latch pieces. The two detailed 96-well plates (NEST 100 µL full-skirt PCR and Corning 360 µL flat-bottom) have a perforated upper sheet and translucent open cups. The inspection fixture uses the NEST plate.

![Pipette discarding a tip and gripper carrying a plate](assets/flex-model/motion.webp)

## Inspect the tip families

![Three 200 µL racks from one simulated deck](assets/flex-model/tip-families.jpg)

From left to right the racks are PE-200A-1-TS, Flex 200 µL standard and Flex 200 µL filtered. The source rack selects the mounted mesh. An unknown third-party load name uses a generic finish. The two PE definitions specify their own rack and pickup dimensions. Small wall thicknesses, colour and the filter insert are illustrative.

## Reproduce the browser measurement

With the [inspection fixture](../automation/flex3d/tests/fixtures/flex_model_inspection.py) loaded, use a local Playwright installation and Chrome to run the optional measurement below. Set `PLAYWRIGHT_MODULE` or `CHROME_BIN` if they are installed outside the default locations.

```sh
node automation/flex3d/tests/measure_model_preview.cjs 'http://127.0.0.1:PORT/viewer.html?key=example' /tmp/flex-model-review
```

The script saves three screenshots and the browser report. It advances the simulation to 3.86 s, then orbits each view at a 960 × 600 framebuffer. It skips the first 10 animation frames and samples the next 96 frame intervals. Draw calls and triangle counts are the browser renderer's counts for the last sampled frame. Browser FPS can be capped by display refresh.

### Local result

One run per revision on Apple M5, Chrome 158.0.8127.90 using ANGLE/Metal. The baseline is `8fb0b12`. Both previews used the same analyzed fixture. The last column measures the 95th percentile of display-frame intervals during the orbit.

| View | Draw calls, before → after | Triangles, before → after | FPS, before → after | p95 ms, before → after |
| --- | ---: | ---: | ---: | ---: |
| Enclosure | 770 → 371 | 336,780 → 475,182 | 60.0 → 60.0 | 16.8 → 16.7 |
| Pipette and rack | 472 → 265 | 230,104 → 413,064 | 60.0 → 60.0 | 16.7 → 16.8 |
| Modules | 703 → 276 | 300,256 → 422,400 | 60.0 → 60.0 | 16.7 → 16.7 |

The uncompressed scene grew from 3.97 MB to 6.33 MB. The viewer shares repeated mesh buffers and batches fixed opaque parts within a body. It redraws Flex when the operator moves the camera, a texture loads, or the scene changes. After the last orbit, 60 idle display intervals caused 60 scene redraws on the baseline and zero in the revised viewer. These results describe browser rendering on this device. Camera inference and network latency require separate measurements.

Project citation: Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.” bioRxiv (2025). [Preprint](https://doi.org/10.1101/2025.09.30.679666)
