#!/usr/bin/env python3
"""Entry point for the headless web streamer (game + status + chat over HTTP)."""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.web_stream import run_web_stream

if __name__ == "__main__":
    run_web_stream()
