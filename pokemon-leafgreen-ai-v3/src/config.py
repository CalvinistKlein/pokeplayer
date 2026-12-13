"""Central runtime configuration for Pokemon LeafGreen Autonomous AI V3."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
ROMS_DIR = ROOT_DIR / "roms"
STATE_DIR = ROOT_DIR / "state"

DEFAULT_ROM_PATH = ROMS_DIR / "leafgreen.gba"
DEFAULT_SYM_PATH = ROOT_DIR / "pokeleafgreen_rev1.sym"
DEFAULT_MAP_GROUPS_PATH = DATA_DIR / "map_groups.json"


@dataclass(frozen=True)
class V3Config:
    """Immutable V3 configuration snapshot with environment overrides."""

    rom_path: Path = field(default_factory=lambda: Path(os.getenv("ROM_PATH", str(DEFAULT_ROM_PATH))))
    sym_path: Path = field(default_factory=lambda: Path(os.getenv("SYM_PATH", str(DEFAULT_SYM_PATH))))
    map_groups_path: Path = field(default_factory=lambda: Path(os.getenv("MAP_GROUPS_PATH", str(DEFAULT_MAP_GROUPS_PATH))))
    state_dir: Path = field(default_factory=lambda: Path(os.getenv("STATE_DIR", str(STATE_DIR))))

    # Quadro P5000 (16 GB VRAM) Ollama endpoint — keep single primary model pinned at num_ctx=20480
    ollama_host: str = field(default_factory=lambda: os.getenv("OLLAMA_HOST", "http://10.42.1.233:11435"))
    ollama_fallback_host: str = field(default_factory=lambda: os.getenv("OLLAMA_FALLBACK_HOST", "http://10.42.1.233:11434"))
    primary_model: str = field(default_factory=lambda: os.getenv("PRIMARY_MODEL", "gemma4:12b"))
    executor_model: str = field(default_factory=lambda: os.getenv("EXECUTOR_MODEL", "gemma4:12b"))
    ollama_num_ctx: int = field(default_factory=lambda: int(os.getenv("OLLAMA_NUM_CTX", "20480")))
    ollama_timeout_sec: int = field(default_factory=lambda: int(os.getenv("OLLAMA_TIMEOUT_SEC", "90")))

    # Deliberate reasoning token budgets under GBNF JSON Schema
    strategist_num_predict: int = 768
    battle_tactician_num_predict: int = 640
    executor_num_predict: int = 384
    recovery_num_predict: int = 384

    # 1x pacing (60 FPS) with exact Gen 3 tile timing
    target_fps: int = 60
    walk_hold_frames: int = 12
    walk_release_frames: int = 4
    ledge_wait_frames: int = 40
    tap_hold_frames: int = 5
    tap_release_frames: int = 7
    real_time_1x: bool = True

    # Strict 15x10 GBA Fog-of-War viewport radius around player sprite (240x160)
    viewport_dx_min: int = -7
    viewport_dx_max: int = 7
    viewport_dy_min: int = -4
    viewport_dy_max: int = 5

    # Fair-play & autonomy invariants
    strict_fair_play: bool = True
    strict_fog_of_war: bool = True
    free_starter_and_naming: bool = True

    @property
    def autosave_path(self) -> Path:
        return self.state_dir / "autosave.ss1"

    @property
    def atlas_path(self) -> Path:
        return self.state_dir / "world_atlas.json"

    @property
    def memory_path(self) -> Path:
        return self.state_dir / "memory_v3.json"

    @property
    def campaign_memory_path(self) -> Path:
        return self.memory_path

    @property
    def llm_metrics_path(self) -> Path:
        return self.state_dir / "llm_metrics.jsonl"


# Compatibility alias for shared low-level hardware/ROM/RAM decoders
V2Config = V3Config
