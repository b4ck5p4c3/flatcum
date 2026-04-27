"""Configuration loading."""

import json
from dataclasses import dataclass

from .log import error


@dataclass
class MachineConfig:
    x_size: float
    y_size: float
    laser_z: float
    spindle_z_home: float
    spindle_z_pre_drill: float
    spindle_z_drill: float
    move_feedrate: float
    laser_beam_diameter: float
    spindle_tool_diameter: float
    x_offset: float = 0.0
    y_offset: float = 0.0


@dataclass
class CamConfig:
    overlap: float
    offset: float
    panel_gap: float = 0.0


@dataclass
class JobConfig:
    laser_power: float
    spindle_power: float
    laser_feedrate: float
    spindle_feedrate: float


@dataclass
class Config:
    machine: MachineConfig
    cam: CamConfig
    job: JobConfig


def load_config(path: str) -> Config:
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        error(f"Failed to load config {path}: {e}")

    try:
        return Config(
            machine=MachineConfig(**data["machine"]),
            cam=CamConfig(**data["cam"]),
            job=JobConfig(**data["job"]),
        )
    except (KeyError, TypeError) as e:
        error(f"Invalid config structure: {e}")
