#!/usr/bin/env python3
"""Entry point for Pokemon LeafGreen AI tabletop HUD & agent."""

import os
import sys
from pathlib import Path

os.environ["QT_ENABLE_HIGHDPI_SCALING"] = "0"
os.environ["QT_SCALE_FACTOR"] = "1"
os.environ["QT_FONT_DPI"] = "96"

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.hud import run_hud

if __name__ == "__main__":
    run_hud()
