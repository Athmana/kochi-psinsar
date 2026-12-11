#!/usr/bin/env python3
"""WP2: discover Sentinel-1 IW SLC scenes and stage SLCs, POEORB orbits and DEM.

Install:  pip install requests boto3 shapely fsspec s3fs asf_search
          (add gcsfs or adlfs for gs:// or az:// destinations)

Credentials (environment variables only, never in git):
  CDSE_USER, CDSE_PASSWORD            Copernicus Data Space (primary)
  EARTHDATA_USER, EARTHDATA_PASSWORD  ASF / NASA Earthdata (fallback)

Run request (AOI, dates, optional track) as a JSON file; flags override it:
  python stage_s1.py --request run_request.json --dry-run
  python stage_s1.py --request run_request.json --track 5 --max-scenes 3

Kochi example without a file (search only):
  python stage_s1.py --bbox 75.85 9.80 76.45 10.20 --start 2019-12-02 \
      --end 2020-05-30 --dest s3://my-bucket/kochi --expect date.txt --dry-run
"""
import argparse, hashlib, json, logging, math, os, re, sys, tempfile, time, zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import boto3
import fsspec
import requests
from botocore import UNSIGNED
from botocore.config import Config
from shapely import wkt as shapely_wkt
from shapely.geometry import MultiPoint, box, shape
from shapely.ops import unary_union

CATALOGUE = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
DOWNLOAD = "https://download.dataspace.copernicus.eu/odata/v1/Products({})/$value"
TOKEN = ("https://identity.dataspace.copernicus.eu/auth/realms/CDSE/"
         "protocol/openid-connect/token")
ORBIT_BUCKET = "s1-orbits"          # us-west-2, public
DEM_BUCKET = "copernicus-dem-30m"   # eu-central-1, public
log = logging.getLogger("stage")


# ---------------------------------------------------------------- discovery
def parse_time(s):
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def search_cdse(aoi, start, end, pol):
    flt = " and ".join([
        "Collection/Name eq 'SENTINEL-1'",
        "Attributes/OData.CSC.StringAttribute/any(a:a/Name eq 'productType' "
        "and a/OData.CSC.StringAttribute/Value eq 'IW_SLC__1S')",
        f"OData.CSC.Intersects(area=geography'SRID=4326;{aoi.wkt}')",
        f"ContentDate/Start ge {start}T00:00:00.000Z",
        f"ContentDate/Start lt {end + timedelta(days=1)}T00:00:00.000Z",
    ])
    url, params, items = CATALOGUE, {"$filter": flt, "$expand": "Attributes", "$top": 100}, []
    while url:
        for attempt in range(1, 9):  # the catalogue is sometimes slow: wait longer and retry
            try:
                r = requests.get(url, params=params, timeout=(30, 240))
                if r.status_code in (429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"server busy ({r.status_code})")
                r.raise_for_status()
                page = r.json()
                break
            except (requests.RequestException, ValueError) as e:
                if attempt == 8:
                    raise
                log.warning("catalogue search problem (try %d of 8), waiting %d s: %s",
                            attempt, 15 * attempt, e)
                time.sleep(15 * attempt)
        items += page["value"]
        url, params = page.get("@odata.nextLink"), None

    scenes = []
    for p in items:
        name = p["Name"].removesuffix(".SAFE")
        # 1SDV/1SSV contain VV; 1SDH/1SSH contain HH
        if name.split("_")[4][-1] != pol[0] or not p.get("Online", True):
            continue
        att = {a["Name"]: a["Value"] for a in p["Attributes"]}
        md5 = next((c["Value"] for c in p.get("Checksum", [])
                    if c.get("Algorithm") == "MD5"), None)
        scenes.append(dict(
            name=name, source="cdse", id=p["Id"], md5=md5, size=p.get("ContentLength"),
            start=p["ContentDate"]["Start"], stop=p["ContentDate"]["End"],
            track=int(att["relativeOrbitNumber"]),
            direction=att["orbitDirection"].upper(),
            published=p.get("PublicationDate", ""),
            footprint=p["GeoFootprint"]))
    return scenes


def asf_scene(r):
    p = r.properties
    return dict(
        name=p["sceneName"], source="asf", url=p["url"], md5=p.get("md5sum"),
        size=p.get("bytes"),
        start=p["startTime"], stop=p["stopTime"], track=int(p["pathNumber"]),
        direction=p["flightDirection"].upper(),
        published=p.get("processingDate", ""), footprint=r.geojson()["geometry"])


def search_asf(aoi, start, end, pol):
    import asf_search as asf
    res = asf.geo_search(
        platform=asf.PLATFORM.SENTINEL1, processingLevel=asf.PRODUCT_TYPE.SLC,
        beamMode=asf.BEAMMODE.IW, intersectsWith=aoi.wkt,
        start=f"{start}T00:00:00Z", end=f"{end}T23:59:59Z")
    return [asf_scene(r) for r in res if r.properties["sceneName"].split("_")[4][-1] == pol[0]]


def coverage(scene, aoi):
    return shape(scene["footprint"]).intersection(aoi).area / aoi.area


def build_stack(scenes, aoi, track, direction, mission, exclude):
    """One track, one scene per date. Returns (stack, warnings)."""
    groups = defaultdict(lambda: defaultdict(list))
    for s in scenes:
        day = s["start"][:10]
        if (day in exclude or (track and s["track"] != track)
                or (direction and s["direction"] != direction)
                or (mission and not s["name"].startswith(mission))):
            continue
        s["coverage"] = round(coverage(s, aoi), 4)
        groups[(s["track"], s["direction"])][day].append(s)
    if not groups:
        raise SystemExit("No scenes match the request.")

    def score(item):
        best = [max(s["coverage"] for s in v) for v in item[1].values()]
        return (sum(c > 0.99 for c in best), sum(best))

    key, days = max(groups.items(), key=score)
    warnings = []
    if len(groups) > 1:
        warnings.append(f"Chose track {key[0]} {key[1]}; others available: "
                        f"{sorted(k for k in groups if k != key)}")
    stack = []
    for day in sorted(days):
        # best coverage first, then the most recently published version
        best = max(days[day], key=lambda s: (s["coverage"], s["published"]))
        if best["coverage"] < 0.99:
            warnings.append(f"{day}: scene covers only {best['coverage']:.0%} of AOI")
        if len(days[day]) > 1:
            warnings.append(f"{day}: {len(days[day])} candidates, kept {best['name']}")
        stack.append(best)
    return stack, warnings


def choose_reference(stack, override):
    """Smallest total normalised temporal + perpendicular baseline."""
    if override:
        for s in stack:
            if s["start"][:10] == override:
                return s, "user override"
        raise SystemExit(f"Reference date {override} is not in the stack.")
    try:
        import asf_search as asf
        anchor = asf.product_search(f"{stack[len(stack) // 2]['name']}-SLC")[0]
        bperp = {r.properties["sceneName"]: r.properties["perpendicularBaseline"]
                 for r in anchor.stack()}
        b = [float(bperp[s["name"]]) for s in stack]
        for s, v in zip(stack, b):
            s["bperp_m"] = v  # relative to the middle scene
        method = "min temporal + perpendicular baseline (ASF)"
    except Exception as e:
        log.warning("No perpendicular baselines (%s); using time only", e)
        b = [0.0] * len(stack)
        method = "min temporal baseline only"
    t = [parse_time(s["start"]).timestamp() for s in stack]
    t_span = (max(t) - min(t)) or 1
    b_span = (max(b) - min(b)) or 1

    def cost(i):
        return sum(abs(t[j] - t[i]) / t_span + abs(b[j] - b[i]) / b_span
                   for j in range(len(stack)))

    return stack[min(range(len(stack)), key=cost)], method


# ---------------------------------------------------------------- storage
class Store:
    """Local folder or object store. A .ok.json sidecar marks a verified file."""

    def __init__(self, root):
        self.fs, self.root = fsspec.core.url_to_fs(root)
        self.url = root.rstrip("/")

    def path(self, key):
        return f"{self.root.rstrip('/')}/{key}"

    def staged(self, key):
        try:
            meta = json.loads(self.fs.cat_file(self.path(key + ".ok.json")))
            return meta if self.fs.size(self.path(key)) == meta["size"] else None
        except FileNotFoundError:
            return None

    def put(self, local, key, **extra):
        self.fs.makedirs(self.path(key).rsplit("/", 1)[0], exist_ok=True)
        meta = dict(uri=f"{self.url}/{key}", size=os.path.getsize(local),
                    sha256=digest(local, "sha256"), **extra)
        self.fs.put_file(str(local), self.path(key))
        if self.fs.size(self.path(key)) != meta["size"]:
            raise IOError(f"Upload size mismatch: {key}")
        self.fs.pipe_file(self.path(key + ".ok.json"), json.dumps(meta).encode())
        return meta


def digest(path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- SLC download
def cdse_token():
    r = requests.post(TOKEN, timeout=60, data={
        "client_id": "cdse-public", "grant_type": "password",
        "username": os.environ["CDSE_USER"], "password": os.environ["CDSE_PASSWORD"]})
    r.raise_for_status()
    return r.json()["access_token"]


def fetch_resumable(get, part, tries=60, label="", min_rate=0, window=180):
    """Download into `part`, resuming with a Range request when the server allows it.

    get(extra_headers) must return a streaming Response. If the server ignores
    Range (answers 200), that attempt restarts the file; if it honours it (206),
    the bytes already on disk are kept. Progress is logged every 15 s.
    If min_rate (bytes/s) is set and the average speed over `window` seconds is lower,
    the attempt is abandoned (counts as a failed try), so a crawling source gives up.
    """
    for attempt in range(1, tries + 1):
        have = part.stat().st_size if part.exists() else 0
        try:
            log.info("%s: connecting (try %d of %d, %.0f MB on disk)",
                     label, attempt, tries, have / 1e6)
            r = get({"Range": f"bytes={have}-"} if have else {})
            if r.status_code == 416:
                m = re.search(r"/(\d+)$", r.headers.get("Content-Range", ""))
                r.close()
                if m and int(m[1]) == have:
                    return  # already complete
                log.warning("%s: 416 on resume, restarting from zero", label)
                part.unlink(missing_ok=True)
                continue
            r.raise_for_status()
            clen = int(r.headers.get("Content-Length") or 0)
            if have and r.status_code == 206:
                mode, total = "ab", have + clen
            else:
                if have:
                    log.warning("%s: server ignored Range, restarting from zero", label)
                mode, total = "wb", clen
            log.info("%s: %s, expecting %.0f MB in total", label,
                     "resuming" if mode == "ab" else "starting", total / 1e6)
            with open(part, mode) as f:
                t_last, n_last = time.time(), f.tell()
                t_win, n_win = t_last, n_last
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
                    if min_rate and time.time() - t_win >= window:
                        rate = (f.tell() - n_win) / (time.time() - t_win)
                        if rate < min_rate:
                            raise IOError(f"too slow: {rate / 1e6:.2f} MB/s over "
                                          f"{window} s (minimum {min_rate / 1e6:.2f})")
                        t_win, n_win = time.time(), f.tell()
                    if time.time() - t_last >= 15:
                        n = f.tell()
                        log.info("%s: %.0f / %.0f MB, %.1f MB/s", label, n / 1e6,
                                 total / 1e6, (n - n_last) / (time.time() - t_last) / 1e6)
                        t_last, n_last = time.time(), n
            r.close()
            got = part.stat().st_size
            if total and got != total:
                raise IOError(f"stream ended early at {got} of {total} bytes")
            return
        except (requests.RequestException, OSError) as e:
            have = part.stat().st_size if part.exists() else 0
            log.warning("%s: connection problem (try %d of %d, kept %.0f MB): %s",
                        label, attempt, tries, have / 1e6, e)
            if attempt == tries:
                raise
            time.sleep(min(60, 10 * attempt))


def download_cdse(scene, target, tries=None, min_rate=None):
    tries = tries or int(os.environ.get("CDSE_TRIES", 60))
    min_rate = min_rate if min_rate is not None else float(os.environ.get("CDSE_MIN_MBPS", 0)) * 1e6  # 0 = never abort for slowness
    url0 = DOWNLOAD.format(scene["id"])

    def get(extra):
        headers = {"Authorization": f"Bearer {cdse_token()}", **extra}  # fresh token each try
        s = requests.Session()
        url = url0
        for _ in range(5):  # follow redirects by hand so the token is kept
            r = s.get(url, headers=headers, stream=True, allow_redirects=False,
                      timeout=(30, 120))
            if r.status_code not in (301, 302, 303, 307, 308):
                break
            url = requests.compat.urljoin(url, r.headers["Location"])
            r.close()
        r._session = s  # keep the session alive while the body streams
        return r

    fetch_resumable(get, target, tries, f"CDSE {scene['name'][:30]}", min_rate=min_rate)


def download_asf(scene, target, tries=60):
    import asf_search as asf
    if scene["source"] != "asf":  # per-scene fallback: same product name at ASF
        hit = asf.product_search(f"{scene['name']}-SLC")[0]
        scene.update(source="asf", url=hit.properties["url"],
                     md5=hit.properties.get("md5sum"))
    box_ = {}

    def get(extra):
        if "s" not in box_:
            box_["s"] = asf.ASFSession().auth_with_creds(
                os.environ["EARTHDATA_USER"], os.environ["EARTHDATA_PASSWORD"])
        try:
            return box_["s"].get(scene["url"], headers=extra, stream=True,
                                 timeout=(30, 120))
        except Exception:
            box_.clear()  # log in again on the next try
            raise

    fetch_resumable(get, target, tries, f"ASF {scene['name'][:30]}")


def verify_zip(scene, path):
    if scene["md5"]:
        if digest(path, "md5").lower() != scene["md5"].lower():
            raise IOError("MD5 mismatch")
    else:
        with zipfile.ZipFile(path) as z:
            if z.testzip():
                raise IOError("Corrupt zip")


def swath_coverage(path, swath, pol, aoi):
    """Check the AOI really falls in the requested sub-swath (e.g. IW3)."""
    pattern = re.compile(rf"/annotation/s1\w-{swath.lower()}-slc-{pol.lower()}-.*\.xml$")
    with zipfile.ZipFile(path) as z:
        name = next(n for n in z.namelist() if pattern.search(n))
        root = ET.fromstring(z.read(name))
    pts = [(float(p.findtext("longitude")), float(p.findtext("latitude")))
           for p in root.iter("geolocationGridPoint")]
    return round(MultiPoint(pts).convex_hull.intersection(aoi).area / aoi.area, 4)


def preflight_asf(scene):
    """Check the ASF login now, so a 401 is found before CDSE has failed 60 times."""
    if not (os.environ.get("EARTHDATA_USER") and os.environ.get("EARTHDATA_PASSWORD")):
        log.warning("ASF fallback is OFF: no Earthdata login given.")
        return False
    try:
        import asf_search as asf
        hit = asf.product_search(f"{scene['name']}-SLC")[0]
        sess = asf.ASFSession().auth_with_creds(
            os.environ["EARTHDATA_USER"], os.environ["EARTHDATA_PASSWORD"])
        r = sess.get(hit.properties["url"], headers={"Range": "bytes=0-1023"},
                     stream=True, timeout=(30, 60))
        r.close()
        if r.status_code in (200, 206):
            log.info("ASF fallback is READY (test download answered %d)", r.status_code)
            return True
        log.warning("ASF fallback will NOT work: HTTP %d (401 = approve the 'Alaska Satellite "
                    "Facility Data Access' app in your Earthdata account and accept the EULA)",
                    r.status_code)
    except Exception as e:
        log.warning("ASF fallback will NOT work: %s", e)
    return False


FAILED_SOURCES = set()  # sources that gave up earlier in this run are tried last


def stage_slc(scene, store, partial, order, swath, pol, aoi):
    key = f"slc/{scene['name']}.zip"
    if meta := store.staged(key):
        log.info("skip %s (already staged)", scene["name"])
        return meta
    # One partial file per source: CDSE and ASF zips are not byte-identical,
    # so a half file from one must never be continued from the other.
    def part(src):
        return partial / f"{scene['name']}.zip.{src}.part"
    order = [x for x in order if x not in FAILED_SOURCES] + [x for x in order if x in FAILED_SOURCES]
    errors = []
    for source in order:
        if source == "cdse" and scene["source"] != "cdse":
            continue
        if source == "asf" and not (os.environ.get("EARTHDATA_USER")
                                    and os.environ.get("EARTHDATA_PASSWORD")):
            log.warning("ASF fallback skipped: EARTHDATA_USER / EARTHDATA_PASSWORD not set")
            errors.append("asf: no Earthdata credentials")
            continue
        target = part(source)
        try:
            log.info("download %s from %s", scene["name"], source)
            {"cdse": download_cdse, "asf": download_asf}[source](scene, target)
        except Exception as e:  # keep the partial file: a later run can resume it
            log.warning("%s failed: %s%s", source, e,
                        "  -> trying the next source" if source != order[-1] else "")
            errors.append(f"{source}: {e}")
            FAILED_SOURCES.add(source)
            continue
        try:
            verify_zip(scene, target)
        except Exception as e:  # a complete but wrong file is useless: remove it
            log.warning("%s file failed verification: %s", source, e)
            errors.append(f"{source}: verification: {e}")
            target.unlink(missing_ok=True)
            FAILED_SOURCES.add(source)
            continue
        break
    else:
        raise RuntimeError(f"{scene['name']}: {errors}")
    cov = swath_coverage(target, swath, pol, aoi)
    if cov < 0.99:
        log.warning("%s: %s covers only %.0f%% of AOI", scene["name"], swath, 100 * cov)
    meta = store.put(target, key, source=scene["source"], md5=scene["md5"],
                     swath_aoi_coverage=cov)
    for src in ("cdse", "asf"):
        part(src).unlink(missing_ok=True)  # also drop the other source's leftover
    return meta


# ---------------------------------------------------------------- orbits, DEM
def public_s3(region):
    return boto3.client("s3", region_name=region, config=Config(signature_version=UNSIGNED))


def list_orbits(s3, mission):
    pages = s3.get_paginator("list_objects_v2").paginate(
        Bucket=ORBIT_BUCKET, Prefix=f"AUX_POEORB/{mission}_")
    return [o["Key"] for page in pages for o in page.get("Contents", [])]


def match_orbit(keys, start, stop, margin=timedelta(seconds=60)):
    def stamp(s):
        return datetime.strptime(s, "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
    hits = []
    for k in keys:
        m = re.search(r"_OPOD_(\d{8}T\d{6})_V(\d{8}T\d{6})_(\d{8}T\d{6})\.EOF$", k)
        if m and stamp(m[2]) <= start - margin and stamp(m[3]) >= stop + margin:
            hits.append((m[1], k))
    if not hits:
        raise RuntimeError(f"No precise orbit for {start}")
    return max(hits)[1]  # newest publication


def dem_keys(aoi, buffer_deg):
    w, s, e, n = aoi.buffer(buffer_deg, join_style=2).bounds
    for lat in range(math.floor(s), math.ceil(n)):
        for lon in range(math.floor(w), math.ceil(e)):
            tile = (f"Copernicus_DSM_COG_10_{'N' if lat >= 0 else 'S'}{abs(lat):02d}_00_"
                    f"{'E' if lon >= 0 else 'W'}{abs(lon):03d}_00_DEM")
            yield f"{tile}/{tile}.tif"


def stage_public(s3, bucket, s3key, store, key, work):
    if meta := store.staged(key):
        return meta
    target = work / Path(s3key).name
    head = s3.head_object(Bucket=bucket, Key=s3key)
    s3.download_file(bucket, s3key, str(target))
    if target.stat().st_size != head["ContentLength"]:
        raise IOError(f"Truncated download: {s3key}")
    meta = store.put(target, key, source=f"s3://{bucket}/{s3key}")
    target.unlink()
    return meta


# ---------------------------------------------------------------- run request
def load_aoi(v):
    """AOI as [lonmin, latmin, lonmax, latmax], a GeoJSON geometry/Feature(Collection)
    (dict, or path to a .geojson file), or a WKT string."""
    if isinstance(v, (list, tuple)) and len(v) == 4:
        return box(*map(float, v))
    if isinstance(v, str):
        if Path(v).is_file():
            v = json.loads(Path(v).read_text())
        else:
            return shapely_wkt.loads(v)
    if isinstance(v, dict):
        t = v.get("type")
        if t == "FeatureCollection":
            return unary_union([shape(f["geometry"]) for f in v["features"]])
        return shape(v["geometry"] if t == "Feature" else v)
    raise SystemExit("aoi must be a bbox list, GeoJSON or WKT")


def read_request(path):
    """Map the run-request JSON onto the command-line option names."""
    req = json.loads(Path(path).read_text())
    allowed = {"aoi", "start", "end", "track", "direction", "mission", "swath", "pol",
               "reference", "exclude_dates", "expect", "source", "dem_buffer",
               "max_scenes", "dest", "workdir"}
    unknown = set(req) - allowed
    if unknown:
        raise SystemExit(f"Unknown run-request keys: {sorted(unknown)}")
    req = {k: v for k, v in req.items() if v not in (None, "", [])}
    if "exclude_dates" in req:
        req["exclude_date"] = req.pop("exclude_dates")
    return req


def keep_nearest(stack, ref, n):
    """Sample runs: the n scenes closest in time to the reference, reference included."""
    t0 = parse_time(ref["start"])
    keep = sorted(stack, key=lambda s: abs((parse_time(s["start"]) - t0).total_seconds()))[:n]
    return sorted(keep, key=lambda s: s["start"])


# ---------------------------------------------------------------- main
def expected_dates(src):
    """Dates (YYYYMMDD or YYYY-MM-DD) from a text file such as date.txt, or from a JSON list."""
    text = "\n".join(map(str, src)) if isinstance(src, (list, tuple)) else Path(src).read_text()
    found = re.findall(r"\b(\d{4})-?(\d{2})-?(\d{2})\b", text)
    return {"-".join(g) for g in found}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--request", help="run-request JSON (aoi, start, end, track, ...); "
                                      "command-line flags override it")
    ap.add_argument("--bbox", nargs=4, type=float,
                    metavar=("LONMIN", "LATMIN", "LONMAX", "LATMAX"))
    ap.add_argument("--start", type=date.fromisoformat)
    ap.add_argument("--end", type=date.fromisoformat)
    ap.add_argument("--dest", help="folder or s3://bucket/prefix")
    ap.add_argument("--max-scenes", type=int,
                    help="sample run: keep only this many scenes around the reference")
    ap.add_argument("--track", type=int)
    ap.add_argument("--direction", choices=["ASCENDING", "DESCENDING"])
    ap.add_argument("--mission", choices=["S1A", "S1B", "S1C", "S1D"])
    ap.add_argument("--swath", default="IW3", choices=["IW1", "IW2", "IW3"])
    ap.add_argument("--pol", default="VV", choices=["VV", "HH"])
    ap.add_argument("--reference", help="override reference date, YYYY-MM-DD")
    ap.add_argument("--exclude-date", action="append", default=[])
    ap.add_argument("--expect", help="file listing the dates the stack should have")
    ap.add_argument("--source", choices=["auto", "cdse", "asf"], default="auto")
    ap.add_argument("--dem-buffer", type=float, default=0.5, help="degrees around AOI")
    ap.add_argument("--workdir", help="scratch space (needs about 10 GB free)")
    ap.add_argument("--dry-run", action="store_true", help="search only")
    pre, _ = ap.parse_known_args(argv)
    req_aoi = None
    if pre.request:
        req = read_request(pre.request)
        req_aoi = req.pop("aoi", None)
        ap.set_defaults(**req)
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if a.bbox:
        aoi = box(*a.bbox)
    elif req_aoi is not None:
        aoi = load_aoi(req_aoi)
    else:
        raise SystemExit("Give an AOI: aoi in the request file, or --bbox")
    for need in ("start", "end", "dest"):
        if not getattr(a, need):
            raise SystemExit(f"Missing {need} (request file or --{need})")
    order = ["cdse", "asf"] if a.source == "auto" else [a.source]
    scenes = []
    for source in order:
        try:
            search = search_cdse if source == "cdse" else search_asf
            scenes = search(aoi, a.start, a.end, a.pol)
            if scenes:
                break
        except Exception as e:
            log.warning("%s search failed: %s", source, e)

    stack, warnings = build_stack(scenes, aoi, a.track, a.direction,
                                  a.mission, set(a.exclude_date))
    ref, method = choose_reference(stack, a.reference)
    if a.max_scenes and len(stack) > a.max_scenes:
        stack = keep_nearest(stack, ref, a.max_scenes)
        warnings.append(f"Sample run: kept {len(stack)} scenes nearest the reference")
        a.expect = None  # a partial stack cannot match the full date list
    expect_check = None
    if a.expect and isinstance(a.expect, str) and not Path(a.expect).is_file():
        warnings.append(f"expect file not found, date check skipped: {a.expect}")
        a.expect = None
    if a.expect:
        want, got = expected_dates(a.expect), {s["start"][:10] for s in stack}
        expect_check = dict(expected=sorted(want), got=sorted(got), match=want == got,
                            missing=sorted(want - got), extra=sorted(got - want))
        if want != got:
            warnings.append(f"Differs from expected. Missing: {sorted(want - got)}; "
                            f"extra: {sorted(got - want)}")

    for s in stack:
        log.info("%s %s %s", "REF" if s is ref else "   ", s["start"][:10], s["name"])
    for w in warnings:
        log.warning(w)
    log.info("%d scenes, reference %s (%s)", len(stack), ref["start"][:10], method)
    if a.dry_run:
        return 0

    if "asf" in order and a.source == "auto":
        preflight_asf(stack[0])
    store = Store(a.dest)
    manifest = dict(
        created=datetime.now(timezone.utc).isoformat(), status="running",
        request={k: str(v) if isinstance(v, date) else v for k, v in vars(a).items()},
        aoi_wkt=aoi.wkt, reference=ref["name"], reference_date=ref["start"][:10],
        reference_method=method, warnings=warnings,
        track=ref["track"], direction=ref["direction"], expect_check=expect_check,
        script_sha256=digest(__file__, "sha256"), python=sys.version.split()[0],
        scenes=[], dem=[], dem_missing=[])
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def save():
        store.fs.makedirs(store.path("manifests"), exist_ok=True)
        store.fs.pipe_file(store.path(f"manifests/{run_id}.json"),
                           json.dumps(manifest, indent=2).encode())

    try:
        orbit_s3, dem_s3 = public_s3("us-west-2"), public_s3("eu-central-1")
        orbit_lists = {}
        partial = Path(a.workdir or tempfile.gettempdir()) / "partial"
        partial.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=a.workdir) as tmp:
            work = Path(tmp)
            for s in stack:
                mission = s["name"][:3]
                if mission not in orbit_lists:
                    orbit_lists[mission] = list_orbits(orbit_s3, mission)
                okey = match_orbit(orbit_lists[mission],
                                   parse_time(s["start"]), parse_time(s["stop"]))
                orbit = stage_public(orbit_s3, ORBIT_BUCKET, okey, store,
                                     f"orbits/{Path(okey).name}", work)
                slc = stage_slc(s, store, partial, order, a.swath, a.pol, aoi)
                manifest["scenes"].append(dict(
                    name=s["name"], date=s["start"][:10], track=s["track"],
                    direction=s["direction"], bperp_m=s.get("bperp_m"),
                    slc=slc, orbit=orbit))
                save()
            for dkey in dem_keys(aoi, a.dem_buffer):
                try:
                    manifest["dem"].append(stage_public(
                        dem_s3, DEM_BUCKET, dkey, store, f"dem/{Path(dkey).name}", work))
                except dem_s3.exceptions.ClientError as e:
                    if e.response["Error"]["Code"] != "404":
                        raise
                    manifest["dem_missing"].append(dkey)  # open-ocean tiles don't exist
        manifest["status"] = "complete"
    except BaseException as e:
        manifest.update(status="failed", error=repr(e))
        raise
    finally:
        save()
    log.info("done: %s/manifests/%s.json", store.url, run_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
