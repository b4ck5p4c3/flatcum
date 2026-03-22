# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**flatcum** is a standalone FlatCAM replacement that generates Klipper GCode for laser PCB etching and drilling directly from KiCad Gerber/drill files. It runs on a dual-carriage CNC (laser + spindle) controlled by Klipper firmware.

## Build & Run

```shell
uv sync                    # install dependencies
uv run flatcum --help      # run via entry point
uv run python -m flatcum   # alternative invocation
```

Dependencies: `shapely`, `pygerber`, `pillow` (managed by uv, see `pyproject.toml`).

No test framework or CI pipeline.

## Architecture

### Module Structure

```
flatcum/
├── __init__.py
├── __main__.py    # CLI (argparse subcommands), pipeline orchestration, KiCad auto-detection
├── config.py      # Config dataclasses (MachineConfig, CamConfig, JobConfig) and JSON loading
├── log.py         # Colored terminal output (info, verbose, error, warn)
├── parsers.py     # Gerber (via pygerber) and Excellon drill parsers → Shapely geometry
├── toolpath.py    # Contour-parallel toolpath generation, GCode output, time estimation
└── debug.py       # Debug PNG generation by re-parsing output GCode (end-to-end validation)
```

### Processing Pipeline

```
KiCad Gerber/Drill files
  → parsers.py: parse Edge_Cuts → board outline, parse copper → MultiPolygon, parse DRL → drill holes
  → __main__.py: compute clearance = board_outline - copper (areas where paint must be removed)
  → toolpath.py: contour-parallel fill of clearance areas (FlatCAM "Standard" paint algorithm)
  → toolpath.py: generate Klipper GCode (USE_LASER/USE_SPINDLE macros)
  → debug.py: re-parse output GCode → PNG visualization (validates full pipeline)
```

### Critical Design Details

- **The laser paints CLEARANCE areas** (board minus copper), NOT the copper itself. The laser removes paint from non-copper areas so chemical etchant dissolves exposed copper. Copper under remaining paint is preserved.

- **Initial offset = cam.offset + beam_radius.** The contour IS the toolpath center. The beam extends beam_radius on each side, so to keep the beam edge `cam.offset` away from copper, the total inward offset must be `offset + beam_diameter/2`.

- **Contour simplification** via Shapely `simplify(tolerance=step/2)` reduces GCode from millions of lines to ~50K while preserving shape. Without this, Shapely's `buffer()` produces extremely dense point clouds.

- **NoCircle2 aperture in pygerber** has a non-zero `diameter` attribute. It's used for macro line primitives (RoundRect edge fills). Must use `_aperture_width()` to extract width — checking only `Circle2`/`Rectangle2` by class name misses these, causing white corner artifacts on pads.

- **pygerber API uses `_command_buffer`** (private attribute with underscore) on `ParsedFile`, not `command_buffer`.

### GCode Output Format

Must match legacy `convert.py` format exactly:
- Init: `G28`, `G21`, `G90`
- Laser: `USE_LASER`, `G0 Z{laser_z}`, contour cycles with `LASER_SET S={power}` / `G1 X Y F{feedrate}` / `LASER_OFF`
- Drill: `USE_SPINDLE`, `G0 Z{z_home}`, spindle ramp-up (half power, `G4 P5000`, full power), drill cycles with Z movements
- All coordinates: `%.4f` format
- Laser travel uses `G1` (not `G0`), drill travel uses `G0`

### Hardware

- Dual-carriage X-axis: carriage 0 = laser, carriage 1 = spindle (offset X=41.99, Y=-16.14 in Klipper config)
- BTT SKR 1.3 controller, TMC2209 drivers
- Spindle slow ramp-up: 50% power for 5s before full power (prevents torque shock)
- Power values 0-255, normalized to 0.0-1.0 PWM by Klipper macros
- Klipper does NOT support G02/G03 arcs reliably — all output is G0/G1 linear moves only

### Test KiCad Project

`~/Projects/lr1121-test-bench/hardware/lr2021-esp32/` — used for development testing:
- 44x43mm board, 2-layer, F_Cu only in Gerber exports
- PTH: 4 holes at 3.2mm (mounting), NPTH: 2 holes at 0.9mm
- RoundRect SMD pads, circle pads, via pads, copper fill regions (G36/G37)

### Config Fields

`config.json` has three sections: `machine` (hardware dimensions/speeds), `cam` (toolpath parameters), `job` (power/feedrate). The `cam.offset` field is the safety margin between copper edge and nearest laser beam edge (NOT the toolpath center offset). Board placement offset (`x_offset`/`y_offset`) can be in config or overridden via CLI flags.
