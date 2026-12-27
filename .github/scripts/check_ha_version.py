"""Fail unless the latest stable Home Assistant release is installed.

pip quietly picks an older release when dependencies conflict, which would
leave the tests passing against a version users have moved on from.
"""

from importlib.metadata import version
import json
import sys
from urllib.request import urlopen

with urlopen("https://pypi.org/pypi/homeassistant/json", timeout=30) as response:
    latest = json.load(response)["info"]["version"]

installed = version("homeassistant")
if installed != latest:
    sys.exit(
        f"::error::Home Assistant {installed} is installed, but {latest} is the "
        "latest release. Check for a dependency holding it back."
    )

print(f"Testing against the latest Home Assistant release, {installed}")
