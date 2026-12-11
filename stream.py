#!/usr/bin/env python3
"""Streamer-style entry point: game, status strip, chat feed. No buttons.

Usage:
    python3 stream.py              # fullscreen
    python3 stream.py --window     # windowed (testing)
    STREAM_PAUSED=1 python3 stream.py   # render only, agent paused
"""

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
os.environ.setdefault("QT_SCALE_FACTOR", "1")
os.environ.setdefault("QT_FONT_DPI", "96")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.stream_view import run_stream

if __name__ == "__main__":
    run_stream()
