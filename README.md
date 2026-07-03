# flatcum

Standalone replacement for FlatCAM — generates Klipper GCode for laser PCB etching and drilling directly from KiCad Gerber/drill files, no GUI needed.

## How it works

1. Parses Gerber (.gbr) and Excellon drill (.drl) files from KiCad
2. Computes clearance areas (board minus copper) that need paint removed
3. Generates contour-parallel laser toolpaths to etch those areas (same algorithm as FlatCAM's Standard paint)
4. Generates optimized drill sequences
5. Outputs Klipper-compatible GCode with `USE_LASER`/`USE_SPINDLE` macros

## Install

```shell
uv sync
```

## Usage

### From a KiCad project directory

The easiest way — auto-detects Edge_Cuts, F_Cu/B_Cu, PTH/NPTH files:

```shell
uv run flatcum convert-kicad -o output.gcode config.json path/to/kicad/gerbers/
```

Auto-flips the board if B_Cu is detected instead of F_Cu.

### From individual Gerber/drill files

```shell
uv run flatcum convert-gcode-drl -o output.gcode config.json \
    board-Edge_Cuts.gbr board-F_Cu.gbr board-PTH.drl board-NPTH.drl
```

Accepts multiple drill files. Use `--flip` for bottom copper.

### Generate debug image from GCode

Visualize any GCode file as a PNG (useful for verifying output before running on the machine):

```shell
uv run flatcum debug -o debug.png config.json output.gcode
```

### Common options

| Flag | Description |
|---|---|
| `-o FILE` | Output file (required) |
| `--debug IMAGE` | Generate debug PNG alongside GCode output |
| `--flip` | Mirror board on X axis (for B_Cu, `convert-gcode-drl` only) |
| `--ignore-via` | Skip via drill holes |
| `--x-offset MM` | Board X offset on machine bed (overrides config) |
| `--y-offset MM` | Board Y offset on machine bed (overrides config) |
| `--rotate`, `-r` | Rotate board 90 degrees (order matters with `--panelize`) |
| `--panelize NxM`, `-p NxM` | Panelize board in NxM grid (e.g., `3x1`) |
| `-v`, `--verbose` | Show detailed progress |

### Rotation and panelization

`--rotate` and `--panelize` can be combined, and the order on the command line determines the order of application:

```shell
# Rotate first, then panelize the rotated board 3 times along X
uv run flatcum convert-kicad -o output.gcode config.json gerbers/ --rotate --panelize 3x1

# Panelize first, then rotate the entire panel
uv run flatcum convert-kicad -o output.gcode config.json gerbers/ --panelize 3x1 --rotate
```

The gap between boards in a panel is set by `cam.panel_gap` in the config (in mm).

#### Examples

**Default** — single board, no transforms:

![Default](docs/images/default.png)

**`--rotate`** — board rotated 90 degrees:

![Rotate](docs/images/rotate.png)

**`--panelize 3x1`** — 3 copies along X with 2mm gap:

![Panelize 3x1](docs/images/panelize-3x1.png)

**`--x-offset 5 --y-offset 5`** — board offset from origin (axes visible at 0,0):

![Offset](docs/images/offset.png)

**`--rotate --panelize 3x1`** — rotate first, then panelize:

![Rotate then panelize](docs/images/rotate-then-panelize.png)

**`--panelize 3x1 --rotate`** — panelize first, then rotate the panel:

![Panelize then rotate](docs/images/panelize-then-rotate.png)

### Multiple designs in one job

`convert-multi` combines **several different KiCad projects** into a single GCode file
(unlike `--panelize`, which tiles copies of one board). Give global/job options first, then
each project directory followed by its own per-project options:

```shell
uv run flatcum convert-multi config.json --pack square -o panel.gcode \
    ./proj-a \
    ./proj-b -r=90 --ignore-via \
    ./proj-c -p 2x1
```

**Per-project options** (after each project directory):

| Flag | Description |
|---|---|
| `--x MM --y MM` | Explicit bottom-left placement (both required together) |
| `-r[=DEG]`, `--rotate[=DEG]` | Rotate in 90° steps (`0`/`90`/`180`/`270`, bare = `90`). Presence pins orientation. |
| `-p NxM`, `--panelize=NxM` | Tile this design in an NxM grid |
| `--flip` | Flip this design on X (for B_Cu) |
| `--ignore-via` | Drop via holes for this design |

**Global options** (before the first project): `-o/--output` (required),
`--pack {x,y,square}`, `--x-offset`, `--y-offset`, `--debug IMAGE`, `-v/--verbose`.
Use `convert-multi -h` for the full list. Attach values with `=` (`-r=90`, `--x=0`).

**Placement is all-or-nothing:**

- **Explicit** — every project sets `--x/--y`. You control exact positions; flatcum warns
  when boards overlap or sit closer than `cam.panel_gap`.
- **Automatic** — no project sets `--x/--y`. A packer arranges them, optimizing the combined
  bounding box for `--pack x` (min width), `y` (min height), or `square` (default, x≈y).
  A project may be auto-rotated 90° to pack tighter **only if it has no `-r` flag** —
  passing `-r` (even `-r=0`) locks its orientation.

## Config

All machine and job parameters are in `config.json`:

```json
{
  "machine": {
    "x_size": 250,               // machine bed X (mm)
    "y_size": 200,               // machine bed Y (mm)
    "laser_z": 55.2,             // Z height for laser focus
    "spindle_z_home": 95,        // spindle Z safe height
    "spindle_z_pre_drill": 85,   // Z before drilling (fast approach)
    "spindle_z_drill": 78,       // Z during drilling
    "move_feedrate": 2400,       // XY travel speed (mm/min)
    "laser_beam_diameter": 0.1,  // laser spot size (mm)
    "spindle_tool_diameter": 0.6 // drill bit diameter (mm)
  },
  "cam": {
    "overlap": 0.8,              // laser pass overlap (0.8 = 80%)
    "offset": 0.02,              // safety margin from copper edge (mm)
    "panel_gap": 2.0             // gap between boards in a panel (mm)
  },
  "job": {
    "laser_power": 180,          // laser power (0-255)
    "spindle_power": 255,        // spindle power (0-255)
    "laser_feedrate": 300,       // laser engraving speed (mm/min)
    "spindle_feedrate": 60       // drilling speed (mm/min)
  }
}
```

Board placement offset (`x_offset`, `y_offset`) can also be added to `machine` for a persistent default.

## Debug image

The debug PNG is generated purely from the GCode file, serving as end-to-end validation of the full pipeline. It shows:

- **Black** — areas the laser will etch (paint removal)
- **White** — untouched areas (copper traces preserved under paint)
- **Blue circles** — drill hole positions (tool diameter)
- **Red line** — X axis (horizontal at Y=0)
- **Green line** — Y axis (vertical at X=0)

Warnings are printed if any drill holes are smaller than the tool diameter.

## Safety checks

- Errors on non-circular holes (slots/routes) — the spindle can only plunge-drill
- Validates all GCode coordinates stay within machine bounds (0 to x_size/y_size)
- Warns if both F_Cu and B_Cu are found in a KiCad directory
- Warns if board origin is not at (0,0) when using transforms
