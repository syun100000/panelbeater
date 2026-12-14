#!/bin/sh
set -eu

CONFIG_FILE="${PANELBEATER_CONFIG:-/config/config}"
mkdir -p "$(dirname "$CONFIG_FILE")"

if [ ! -f "$CONFIG_FILE" ]; then
    panelbeater config --write "$CONFIG_FILE"
fi

python3 - "$CONFIG_FILE" <<'PY'
import configparser
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
if not re.search(r"^\s*\[panelbeater\]\s*$", text, re.MULTILINE):
    text = "[panelbeater]\n" + text

parser = configparser.ConfigParser(interpolation=None)
parser.read_string(text)
section = parser["panelbeater"]
host_id = section.get("host_id", "").strip()
if not re.fullmatch(r"[0-9a-fA-F]{16}", host_id):
    section["host_id"] = uuid.uuid4().hex[:16]
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            parser.write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
PY

exec panelbeater "$@"
