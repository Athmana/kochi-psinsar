#!/usr/bin/env python3
"""Fill project_topsar.conf.tmpl from environment variables.

Usage: render_config.py <template> <output>

Any variable not set in the environment falls back to the default below.
Defaults describe the Kochi study (AOI, IW3 stack) and small, safe
resource settings (CPU=4, CACHE=8G) so it runs on a laptop.
"""
import os
import sys
from string import Template

DEFAULTS = {
    # folders inside the container
    "PROJECTFOLDER": "/work",
    "GRAPHSFOLDER": "/work/graphs",
    # processing options
    "OVERWRITE": "N",
    "SMARTHDD": "N",
    "PLOTTING": "N",
    "SENSOR": "S1",
    "POLARISATION": "VV",
    "MASTER": "",
    "MASTERSEL": "MANUAL",
    "EXTDEM": "",
    # Kochi AOI (WGS84 bounding box)
    "AOI_MODE": "BBOX",
    "LONMIN": "75.85",
    "LATMIN": "9.80",
    "LONMAX": "76.45",
    "LATMAX": "10.20",
    "WKT": "",
    "AOI_FILE": "",
    # stack description (not used for downloading)
    "TRACK": "",
    "START": "2019-12-02",
    "END": "2020-05-30",
    "SAT": "S1A",
    # SNAP inside the container
    "SNAP_INSTALLATION_FOLDER": "/opt/snap",
    "SNAP_HOME_DIR": "/root/.snap",
    # per-job resources
    "CPU": "4",
    # gpt requires CACHE < Java heap. SNAP's default heap is 5G (-Xmx5G),
    # so the default cache is 3G. If you raise JAVA_XMX, raise CACHE too
    # (rule of thumb: CACHE about 70% of JAVA_XMX).
    "CACHE": "3G",
}


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: render_config.py <template> <output>")
    template_path, output_path = sys.argv[1], sys.argv[2]

    values = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in os.environ:
            values[key] = os.environ[key]

    with open(template_path, encoding="utf-8") as f:
        text = Template(f.read()).substitute(values)

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"wrote {output_path}")


if __name__ == "__main__":
    main()
