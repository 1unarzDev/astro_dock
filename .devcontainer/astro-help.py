#!/usr/bin/env python3
"""astro help moved to tools/astro/help.py; this path stays for the shell's `help` and the images that copy it."""
import importlib.util
import os
from pathlib import Path
import sys

for root in (Path(__file__).resolve().parents[1], Path(os.environ.get('ROS_WS') or '/nonexistent')):
    path = root / 'tools' / 'astro' / 'help.py'
    if path.is_file():
        spec = importlib.util.spec_from_file_location('astro_help', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.exit(module.main())
sys.exit('astro help: no tools/astro/help.py here or under $ROS_WS')
