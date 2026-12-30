"""The tests keep their temporary files in a folder of their own, so that the code
under test never cleans up in the one that everything on this computer shares."""

from __future__ import annotations

import atexit
import shutil
import tempfile

tempfile.tempdir = tempfile.mkdtemp(prefix="agent-tests-")
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)
