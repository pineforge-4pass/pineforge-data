"""Ask the installed program something: scripts/try_wheels.py runs this on every system.

It lies beside the core because it knows the program's own words; the two change together.
"""

import shutil
import subprocess
import sys
from pathlib import Path

program = shutil.which("pineforge-host", path=str(Path(sys.executable).parent))
assert program is not None
help_text = subprocess.run(
    [program, "--help"], check=True, capture_output=True, text=True, timeout=60
).stdout
assert help_text.startswith("Usage: pineforge-host"), help_text
