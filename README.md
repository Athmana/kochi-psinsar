# Kochi PS-InSAR: WP2

Finds and downloads Sentinel-1 images, orbit files and the height map.
Copernicus is the main source. ASF is the backup.

## How to run (Windows)
    powershell -ExecutionPolicy Bypass -File .\run_kochi.ps1 -Reference 2020-02-12

## Needed
- Python 3.9 or newer
- A Copernicus Data Space account

## Notes
- Uses Sentinel-1A only, track 165, IW3
- Finds 15 images.
- IW3 covers about 99% of the area
- Not yet done: saving to cloud storage
