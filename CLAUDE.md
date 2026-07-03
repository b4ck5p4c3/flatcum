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
  → __main__.py: apply transforms (rotate/panelize) in CLI order
  → __main__.py: compute clearance = board_outline - copper (areas where paint must be removed)
  → toolpath.py: contour-parallel fill of clearance areas (FlatCAM "Standard" paint algorithm)
  → toolpath.py: generate Klipper GCode (USE_LASER/USE_SPINDLE macros)
  → debug.py: re-parse output GCode → PNG visualization (validates full pipeline, GCode-driven)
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

### Transforms (Rotate & Panelize)

- **`--rotate` / `-r`** and **`--panelize NxM` / `-p NxM`** flags use a custom argparse `_AppendTransform` action that records transforms in CLI order into a `transforms` list. This preserves execution order (e.g., `--rotate --panelize 3x1` vs `--panelize 3x1 --rotate` produce different results).

- Transforms operate on three geometry types simultaneously: `board_outline` (Polygon/MultiPolygon), `copper` (MultiPolygon), `holes` (list[DrillHole]). They are applied after parsing/flipping but before clipping and clearance computation.

- **`rotate_all()`**: Rotates 90° CCW via `shapely.affinity.rotate(geom, 90, origin=(0,0))`, then translates to keep min coords at origin. Drill holes use manual math: `(x,y) → (-y, x)` plus the same translation.

- **`panelize_all()`**: Tiles NxM copies with `gap` spacing. The panel outline is `unary_union` of individual outlines (NOT a bounding box), so gaps between boards are NOT included in clearance and won't be lasered.

- Origin warning: emitted if `board_outline.bounds` min x/y is not ~0 before transforms.

### Multi-design jobs (`convert-multi`)

Combines **several different KiCad projects** into one GCode job (as opposed to `--panelize`,
which tiles copies of a *single* board).

```shell
uv run flatcum convert-multi config.json --pack square -o panel.gcode \
    ./proj-a \
    ./proj-b -r=90 --ignore-via \
    ./proj-c -p 2x1
```

- **Hand-parsed CLI, not argparse.** `main()` intercepts `convert-multi` from `sys.argv`
  before argparse (argparse can't express a repeating "positional + its own options"
  grammar). `_parse_multi_args()` splits tokens into a leading global block and one block per
  project directory (a bare, non-option token starts a new block), using `_MULTI_VALUE_FLAGS`
  for boundary detection. Global block → `_parse_multi_global()`; each project → `_parse_multi_project()`.
- **Per-project flags:** `--x/--y` (explicit placement), `-r[=DEG]`/`--rotate[=DEG]`
  (0/90/180/270, bare=90), `-p NxM`/`--panelize=NxM`, `--flip`, `--ignore-via`. Attached
  value form (`-r=90`, `--x=0`) keeps the value in one token so the splitter never mistakes
  it for a project path. `--rotate`/`--panelize` build the same per-design `transforms` list
  in CLI order that single-design commands use.
- **Placement is all-or-nothing** (`run_multi_pipeline`): every project has `--x/--y`
  (explicit mode) or none do (auto-pack mode); mixing errors out.
  - *Explicit mode:* `translate_all()` each design to its `(x,y)`, then `_warn_overlaps()`
    warns on overlapping bounding boxes or edge-to-edge gaps below `cam.panel_gap`.
  - *Auto-pack mode:* `packing.pack_designs()` (greedy shelf packer) arranges designs on the
    bed (`machine size − offset`, `gap=cam.panel_gap`). Objective `--pack x|y|square`
    (default `square`) sweeps candidate row widths. A project may be auto-rotated 90° **only
    if its `-r` flag is absent** (`allow_rotate = not rotate_pinned`); presence of `-r` (even
    `-r=0`) pins orientation.
- After placement, outlines/copper are merged with `unary_union` and holes concatenated, then
  the shared `_finalize_and_write()` runs the identical clearance→toolpath→GCode→thumbnail→
  debug tail. `run_pipeline` (single design) was refactored to reuse `_parse_design()` +
  `_finalize_and_write()`, so single-design output is byte-identical to before.

### Debug Image

- **Fully GCode-driven**: all positional data (laser paths, drill positions) comes from re-parsing the GCode file. Only `laser_beam_diameter` and `spindle_tool_diameter` come from config.
- Drill positions are extracted from GCode by tracking `G0 X Y` moves in the `USE_SPINDLE` section.
- Image bounds always include origin (0,0) so axis lines are visible.
- Axis lines (red=X, green=Y) are drawn after LANCZOS downscale for crisp 1px rendering.

### Test KiCad Project

`~/Projects/window-detector-v2/` — used for development testing.

### Config Fields

`config.json` has three sections: `machine` (hardware dimensions/speeds), `cam` (toolpath parameters), `job` (power/feedrate). The `cam.offset` field is the safety margin between copper edge and nearest laser beam edge (NOT the toolpath center offset). `cam.panel_gap` is the gap between boards in a panelized layout (mm). Board placement offset (`x_offset`/`y_offset`) can be in config or overridden via CLI flags.
