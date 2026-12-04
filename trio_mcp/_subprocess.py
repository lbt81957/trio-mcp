"""Subprocess flags shared by Windows and POSIX launch sites."""

import os
import subprocess

CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
