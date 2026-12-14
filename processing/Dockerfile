FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

# Basic tools + Python
RUN apt-get update && apt-get install -y --no-install-recommends \
    wget ca-certificates python3 python3-pip \
    libgfortran5 libxext6 libxrender1 libxtst6 libxi6 fontconfig \
    && rm -rf /var/lib/apt/lists/*

# Download and silently install SNAP
ARG SNAP_URL="https://download.esa.int/step/snap/13.0/installers/esa-snap_sentinel_linux-13.0.0.sh"
COPY snap_varfile /tmp/snap_varfile
RUN wget -q -O /tmp/snap_installer.sh "$SNAP_URL" \
    && chmod +x /tmp/snap_installer.sh \
    && /tmp/snap_installer.sh -q -varfile /tmp/snap_varfile \
    && rm /tmp/snap_installer.sh

ENV PATH="/opt/snap/bin:${PATH}"

# The snap2stamps scripts import geopandas (AOI handling)
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3-geopandas \
    && rm -rf /var/lib/apt/lists/*

# GDAL command-line tools, used to merge the staged DEM tiles into one GeoTIFF
RUN apt-get update && apt-get install -y --no-install-recommends \
    gdal-bin \
    && rm -rf /var/lib/apt/lists/*

# Your scripts and graphs
COPY snap2stamps /opt/snap2stamps

# Patch: step 1 had the sub-swath list fixed to IW1,IW2,IW3. Read it from the
# IW_LIST variable instead (the build stops if the line was not found).
RUN sed -i 's/^IWlist=.*/IWlist=os.environ.get("IW_LIST","IW1,IW2,IW3").split(",")/' \
        /opt/snap2stamps/bin/topsar_step_1_splitting_master_multi_IW.py \
    && grep -q 'IW_LIST' /opt/snap2stamps/bin/topsar_step_1_splitting_master_multi_IW.py

# Config template, renderer and entrypoint (kept last, so editing them
# does not repeat the big SNAP download)
COPY project_topsar.conf.tmpl /opt/project_topsar.conf.tmpl
COPY render_config.py /opt/render_config.py
COPY entrypoint.sh /entrypoint.sh
# strip Windows line endings, which would break the bash script
RUN sed -i 's/\r$//' /entrypoint.sh /opt/render_config.py \
    && chmod +x /entrypoint.sh

WORKDIR /work
ENTRYPOINT ["/entrypoint.sh"]
CMD ["help"]
