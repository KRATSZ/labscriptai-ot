# Flex model review

The same Flex chassis is assembled from each protocol analysis. The model supports single- and eight-channel Flex instruments on either mount and a gripper. The 96-channel head is outside this model's coverage. No photograph, robot connection or saved bench layout is needed.

![Exterior and interior studio renders of the same simulated move from C4 to B2](assets/flex-model/studio.jpg)

Both views show frame 152 of the staging example below. The Blender render uses separate studio lighting and materials. Its 965 named geometries came from the browser scene. After reopening the file, all ten moving bodies retained the simulator's translations across 508 samples at 30 fps. This checks export consistency only. The browser views below use real-time lighting.

The front frame has a curved edge around the door, separate hinge barrels and a recessed diffuser surround. The top window, side panel joint, rail trim and display housing are illustrative. The screen shows a static preview of the loaded analysis. It has no connection to the robot.

The plugin exports meshes in metres, with body-local poses and the IDs used by the playback timeline. Each geometry has a name, a body name and a material name in `view.json`. The browser reads the exported geometry. A Blender importer or a camera replay can bind moving parts to those same bodies. Resolve names against each export. Numeric IDs and generated labware prefixes depend on the loaded deck. Use the matching analysis to identify a particular plate across different protocols.

New Flex exports declare `body_interpolation` as `smoothstep`. For elapsed fraction `u` between two key times, use `u²(3 − 2u)` for body translation and quaternion slerp for orientation. This matches the Flex simulator's acceleration and deceleration between poses. Unmarked exports retain linear playback. Dynamic appearance fields keep their existing interpolation.

For the two dry examples below, we sampled the browser body transforms at 30 Hz and compared them with the local simulator at the same times. Across 10,138 body positions the largest discrepancy fell from 49.48 mm to under 0.012 mm. This checks numerical consistency between renderers only. Physical trajectory accuracy and timing remain unverified.

## Geometry sources

| Source | Use in this model |
| --- | --- |
| [Flex specifications](https://opentrons.com/robots/flex) and [robot description](https://docs.opentrons.com/flex/system-description/robot/) | The nominal outer envelope is 870 × 690 × 840 mm. A 7-inch screen, removable deck plates, the blue rear-left clip and three clear clips follow the product references. The display image, side panels, rear cover, lighting and internal framing are visual estimates. |
| [Deck definition in this plugin](../automation/flex3d/cad/flex/deck/ot3_standard.json) and [module caddies](https://docs.opentrons.com/flex/modules/caddy/) | Slot placement, staging offsets and module interfaces. The magnetic block rests on the slot. A powered module, trash bin or chute replaces the standard panel. The thermocycler occupies A1 and B1. |
| [Staging area quickstart, pp. 1–3](https://insights.opentrons.com/hubfs/Products/Flex/Staging%20Area%20Slot%20Quickstart%20Guide.pdf) | The adapter has a single base spanning columns 3 and 4. The recessed inserts, ribs on the guides, fasteners, seam width and edge radii are visual estimates. Only slot origins and the raised seat height follow the deck definition. |
| [Mount offsets](https://github.com/Opentrons/opentrons/blob/v9.1.2/api/src/opentrons/config/defaults_ot3.py#L77-L79), [single-channel](https://github.com/Opentrons/opentrons/blob/v9.1.2/shared-data/pipette/definitions/2/geometry/single_channel/p1000/3_6.json), [eight-channel](https://github.com/Opentrons/opentrons/blob/v9.1.2/shared-data/pipette/definitions/2/geometry/eight_channel/p1000/3_6.json) and [gripper](https://github.com/Opentrons/opentrons/blob/v9.1.2/shared-data/gripper/definitions/1/gripperV1.3.json) in v9.1.2 | With the right single-channel nozzle at (0, 0) mm, the left single-channel nozzle is at (−54, 0), the left eight-channel A nozzle at (−54, +6), and the jaw centre at (+71.55, −4.575). Positive Y points toward the rear. These are nominal XY offsets. Vertical profiles and the mounting structure are approximations. |
| [Opentrons Labware Library](https://labware.opentrons.com/) and [definition format](https://docs.opentrons.com/flex/labware/definitions/) | Use the definition selected by the analysis for well centres, tip length and rack dimensions. Official Flex racks have distinct filtered and unfiltered load names. |
| [Local PE definitions](../automation/labware/pe_tiprack_config.json) | The PE-50A-1-TS and PE-200A-1-TS use project-supplied dimensions and overlap values. Identical nominal volume or tip length is insufficient to identify their rack or mounted appearance. |
| [Supplier catalogue listing both PE part numbers](https://www.bio-equip.com/otherproduct29143_2420.html) | Additional identification reference. PE rack colour, lip thickness and profile details remain schematic. |
| [Official Flex tip-rack guide](https://docs.opentrons.com/flex/labware/types/#tip-racks) | The rack colours are green for 20 µL, magenta for 50 µL, yellow for 200 µL and blue for 1000 µL. The black base is reusable. |
| [Official Flex product demos](https://opentrons.com/products/opentrons-flex-robot) | Visual reference for the enclosure, rails and instrument interfaces. |
| [Upstream geometry tree inspected](https://github.com/Opentrons/opentrons/tree/a5c0b893399fc93b95f19c41086d0f14b94e9d2a/shared-data/pipette/definitions/2/geometry) | All 13 pipette glTF files at this revision were empty placeholders. The asset search did not identify a complete Flex mechanical assembly with downloadable, redistributable geometry. |
| [Editable module assets and provenance](../automation/flex3d/cad/flex/modules/detailed/README.md) | Project-authored module meshes and joint groups. Fine surface profiles, reflections and small fixtures are visual approximations. |

## Thermocycler lid

The closed module has a silver panel, a raised centre cover and a narrow black housing at the hinge end. The yellow warning sign is geometry on that housing. The front diffuser and button ring stay on the base. Their appearance is fixed and conveys no instrument state. Panel heights, seams, bevels and the rear relief are estimates from local top and side photographs. The heater pad, hinge pivot, addressable origin and separate collision proxy retain their previous coordinates.

## Carriage and gripper motion

<img src="assets/flex-model/arm-raised.jpg" width="49%" alt="Retracted slide beside the two pipettes"> <img src="assets/flex-model/arm-lowered.jpg" width="49%" alt="The dark slide extended below the stationary upper cover">

Frames 48 and 86 of the staging example use one camera. Watch the lower edge of the white upper cover relative to the pipette labels. It stays with the carriage while the dark slide and the lower white block descend. The narrow rails on each pipette now extend to the dark lip below the printed face. The print still follows the instrument selected by the analysis.

The [Flex gripper overview](https://docs.opentrons.com/flex/system-description/gripper/) identifies the separate extension mount. The slide profile, panel seams and finishes are visual estimates. The cover uses four separate walls so the clearance check can inspect the moving insert throughout its stroke. The existing jaw axes, contact faces, pipette sites and key times are unchanged.

When binding an export, look up each part by name. The upper cover (`gripper_housing` and its side and rear walls), cap, extension and screws follow `carriage`. The `gripper_slide` and `gripper_base` follow `gripper`. The paddles still follow their individual jaw bodies. The older studio, motion and deck examples on this page predate this split.

## Inspect the result

From `automation/flex3d`, run the installed Flex Python with `-m sim.web_player --protocol tests/fixtures/flex_model_inspection.py` and open the printed URL. The dry inspection fixture opens the thermocycler, picks up one tip and discards it at A3, then carries the empty plate to the thermocycler. Pick the machine view to orbit the enclosure or the deck view to inspect the tips.

![Three fixed views before and after the Flex model update](assets/flex-model/comparison.jpg)

The A3 waste bin has a rolled lip. The thermocycler lid carries the silver hinge cover and heated pad together. The Heater-Shaker has independently moving latch pieces. Open circular wells are drawn for NEST 100 µL PCR and 200 µL flat, Corning 360 µL flat and Opentrons 200 µL PCR full-skirt plates. The NEST 2 mL deep plate and three NEST reservoir definitions use open rectangular wells. The aluminium block and PCR adapter have recessed openings. The original named analytical shapes still drive well targeting and clearance checks.

![Pipette discarding a tip and gripper carrying a plate](assets/flex-model/motion.webp)

## Change the deck

Run `-m sim.web_player --protocol tests/fixtures/flex_staging_inspection.py` from the same directory. In this [second dry example](../automation/flex3d/tests/fixtures/flex_staging_inspection.py), the gripper moves an empty plate from C4 to B2 to D4. The raised seats are 14.5 mm above the normal deck plane. The script uses an eight-channel pipette on the left and a single-channel pipette on the right. Switching scripts rebuilds the deck without carrying over the extra slots.

![A gripper carrying the plate from C4 with the magnetic block on C3](assets/flex-model/staging.jpg)

<img src="assets/flex-model/deck-detail.jpg" width="49%" alt="Raised C4 and D4 seats and recessed clip screws beside the magnetic block"> <img src="assets/flex-model/deck-top.jpg" width="49%" alt="Overhead view of the straight row seam through columns 3 and 4">

These two Blender views show the revised deck at frame 249. Each corner has a recessed tab with a bevelled screw head. The blue guide marks the rear left corner. The raised ribs stay outside the seating area. Tab profiles, screw locations and the appearance of the transparent resin are visual estimates. The browser approximates transmission through each rib using alpha blending.

In each selected row the normal panel at position 3 extends under the raised seat at position 4. C4 and D4 share the same top plane. The seam between rows continues through both columns. The oblique view shows the step at the boundary of columns 3 and 4. The 96 metal collars on the magnetic block have open centres and sit below its nominal 38 mm labware interface. The ring profiles are approximate.

The [assembly tests](../automation/flex3d/tests/test_flex_assembly.py) cover all 16 choices of staging rows. The C4/D4 test transforms the actual mesh vertices back into robot coordinates and compares the upper planes, base edges, row gap and clip heights. Its tolerances apply only to the exported geometry.

The analysis supplies evidence about fixtures. A load or move that refers to A4–D4 requests the corresponding shelf, including a destination that starts empty. The planner rejects pipette access to wells on a staged plate. An unused fixture absent from the command stream cannot be inferred. The clearance sweep samples keyframes and 80 ms intervals using bounding boxes, including the raised shelves. Clip ribs, handles and fasteners are illustrative. This check cannot certify physical clearances on a particular machine.

When reusing a camera recording, rebuild the bindings from the new export and reproject the measured landmarks with the current tool offsets. A replay can still look plausible with stale offsets. Keep observed locations, inferred poses and missing evidence distinct. A simulated step or a camera observation alone cannot confirm a physical outcome.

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
| Enclosure | 770 → 414 | 336,780 → 405,850 | 60.0 → 60.0 | 16.8 → 16.8 |
| Pipette and rack | 472 → 288 | 230,104 → 327,344 | 60.0 → 60.0 | 16.8 → 16.7 |
| Modules | 703 → 299 | 300,256 → 336,776 | 60.0 → 60.0 | 16.8 → 16.7 |

The uncompressed scene grew from 3.97 MB to 6.49 MB. The viewer shares repeated mesh buffers and batches fixed opaque parts and deck clips within a body. It redraws Flex when the operator moves the camera, a texture loads, or the scene changes. After the last orbit, 60 idle display intervals caused 60 scene redraws on the baseline and zero in the revised viewer. These results describe browser rendering on this device. Camera inference and network latency require separate measurements.

Project citation: Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.” bioRxiv (2025). [Preprint](https://doi.org/10.1101/2025.09.30.679666)
