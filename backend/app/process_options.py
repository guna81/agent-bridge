"""Console options for background subprocesses with redirected I/O."""
import os
import subprocess


def hidden_console_options() -> dict[str, int]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}
