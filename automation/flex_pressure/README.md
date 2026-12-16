# Flex pressure diagnostic

Run this standalone tool on a trusted computer on the Flex LAN. It requests individual left S0 pressure readings for about 12 seconds at a target of 30 reads/s. It does not run protocols, move hardware, change thresholds, install keys or modify firmware. It is independent of the 3D model, tracker and plugin runtime.

Reserve the instrument for the entire test. The checks are periodic and cannot lock out another operator. The supported configuration is Flex API 9.0.0, firmware 68 and a ready left single-channel 1000 with no tip. No run, maintenance session or notebook kernel may be active. Use only an authorized, isolated network. The [onboard Jupyter service](https://docs.opentrons.com/flex/advanced-operation/jupyter-notebook/) and robot API use unencrypted LAN connections. This tool creates a temporary kernel for the fixed sensor cell and requests its deletion on exit. If the connection fails, verify cleanup before retrying.

## Run from this directory

Use a separate Python 3.12 environment with `python -m pip install -r requirements.txt`. Set `FLEX_IP` and `FLEX_SERIAL` in the local environment to the reserved instrument's private IPv4 address and expected serial. Keep device settings outside Git.

- `python acquire.py --capture` records pressure only and attempts a CAN cross-check.
- `python acquire.py --capture --cameras PATH_TO_PROFILE` also reads frame times on Windows with PowerShell and WinRT. Reserve the three cameras first. Some USB models request exclusive access and fall back to shared mode. No images are saved. Supply a local JSON profile with two objects, `device_names` and `offset_ms`. Both must map `top`, `side` and `front` to the exact device names and measured timing corrections respectively. Corrections are subtracted from the WinRT timestamps. Recheck them if device settings change.
- `python report.py SESSION_DIRECTORY` rebuilds a report offline. `python -m unittest test_pressure` runs synthetic tests without opening devices.

## Read the result

Each capture prints its own directory under `.agent-runs/flex-pressure/`. Open `report.html` for interactive replay or read `stats.json`. A `pressure.partial` file means capture did not finish successfully. Each completed `pressure.jsonl` row contains robot request and return times in UTC nanoseconds followed by the driver's numeric output. The read rate measures successful single reads. It does not establish the ADC sample rate. Optional `can.json` holds filtered pressure events. Verification requires the ordered request/response sequence and matching signed fixed-point values. A log timestamp can lag a read.

With cameras, `paired.json` stores frame tags and clock probes. `matched.csv` links each accepted group to its nearest read midpoint using the top camera. A group may span up to 50 ms. The clock estimate intersects request/response bounds assuming a constant clock offset. Inconsistent bounds or insufficient overlap fail the alignment. These are software timestamps. Exposure, conversion delay and physical action alignment remain unmeasured.

[LabscriptAI Research Citation License](../../LICENSE) · Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.” bioRxiv, 2025. [DOI 10.1101/2025.09.30.679666](https://doi.org/10.1101/2025.09.30.679666).
