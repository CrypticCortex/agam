#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Show error-triggered lessons after Bash commands using the pre-hook session."""

import json
import sys

if __package__:
    from .lesson_activate import activate
else:
    from lesson_activate import activate


def main():
    data = json.load(sys.stdin)
    if data.get("tool_name") != "Bash":
        return
    output = data.get("tool_response", data.get("tool_output", {}))
    if isinstance(output, dict):
        stdout, stderr = output.get("stdout", ""), output.get("stderr", "")
        if not stdout and not stderr:
            stdout = json.dumps(output, ensure_ascii=False)
        text = stdout + "\n" + stderr
    else:
        text = str(output) + "\n"
    if len(text.strip()) >= 5:
        activate(data, "error", [text])


if __name__ == "__main__":
    main()
