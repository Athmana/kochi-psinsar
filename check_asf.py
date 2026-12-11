"""Test the ASF / Earthdata login before a long download.
Usage (PowerShell, same window where EARTHDATA_USER / EARTHDATA_PASSWORD are set):
  D:\\PSI_Kochi\\venv\\Scripts\\python.exe check_asf.py S1A_IW_SLC__1SDV_...   (scene name, with or without -SLC)
It asks ASF for the first 1 KB of the file. 206 or 200 = authorised. 401 = app not approved."""
import os, sys
import asf_search as asf
name = sys.argv[1].removesuffix(".zip").removesuffix("-SLC")
hit = asf.product_search(f"{name}-SLC")[0]
url = hit.properties["url"]
print("scene url:", url, "| size MB:", round((hit.properties.get("bytes") or 0) / 1e6))
try:
    s = asf.ASFSession().auth_with_creds(os.environ["EARTHDATA_USER"], os.environ["EARTHDATA_PASSWORD"])
except Exception as e:
    sys.exit(f"LOGIN FAILED: {e}")
r = s.get(url, headers={"Range": "bytes=0-1023"}, stream=True, timeout=60)
print("status:", r.status_code, "| Content-Range:", r.headers.get("Content-Range"))
print("RESUME SUPPORTED" if r.status_code == 206 else "server ignored Range" if r.status_code == 200 else "NOT AUTHORISED / ERROR: " + r.text[:300])
