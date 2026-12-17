#!/usr/bin/env python3
"""Root-level launcher for the S06 export/preflight script.

Usage:
    python export_artwork.py <requirements.json> <figure_script.py> <output_dir>

The implementation lives in scripts/export_artwork.py; this thin launcher
makes the documented command name available at the skill root as well.
"""
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "scripts" / "export_artwork.py"
sys.argv[0] = str(TARGET)
runpy.run_path(str(TARGET), run_name="__main__")
