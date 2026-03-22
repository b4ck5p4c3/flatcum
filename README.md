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
| `-v`, `--verbose` | Show detailed progress |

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
    "offset": 0.02               // safety margin from copper edge (mm)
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

The debug PNG shows what the GCode will do on the board:

- **Black** — areas the laser will etch (paint removal)
- **White** — untouched areas (copper traces preserved under paint)
- **Green circles** — required drill hole diameter
- **Blue circles** — actual tool diameter (overlaid)

Warnings are printed if any drill holes are smaller than the tool diameter.

## Safety checks

- Errors on non-circular holes (slots/routes) — the spindle can only plunge-drill
- Validates all GCode coordinates stay within machine bounds (0 to x_size/y_size)
- Warns if both F_Cu and B_Cu are found in a KiCad directory
