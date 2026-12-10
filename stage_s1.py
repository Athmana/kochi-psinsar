#!/usr/bin/env python3
"""WP2: discover Sentinel-1 IW SLC scenes and stage SLCs, POEORB orbits and DEM.

Install:  pip install requests boto3 shapely fsspec s3fs asf_search
          (add gcsfs or adlfs for gs:// or az:// destinations)

Credentials (environment variables only, never in git):
  CDSE_USER, CDSE_PASSWORD            Copernicus Data Space (primary)
  EARTHDATA_USER, EARTHDATA_PASSWORD  ASF / NASA Earthdata (fallback)

Kochi example (search only, then stage):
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
from shapely.geometry import MultiPoint, box, shape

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
        r = requests.get(url, params=params, timeout=60)
        r.raise_for_status()
        page = r.json()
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
            name=name, source="cdse", id=p["Id"], md5=md5,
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


def download_cdse(scene, target, tries=10):
    """Retry dropped connections, each time from the start of the file."""
    for attempt in range(1, tries + 1):
        try:
            headers = {"Authorization": f"Bearer {cdse_token()}"}
            url = DOWNLOAD.format(scene["id"])
            with requests.Session() as s:
                for _ in range(5):  # follow redirects by hand so the token is kept
                    r = s.get(url, headers=headers, stream=True,
                              allow_redirects=False, timeout=300)
                    if r.status_code not in (301, 302, 303, 307, 308):
                        break
                    url = requests.compat.urljoin(url, r.headers["Location"])
                r.raise_for_status()
                with open(target, "wb") as f:  # CDSE refuses Range (416)
                    for chunk in r.iter_content(8 << 20):
                        f.write(chunk)
            return
        except requests.RequestException as e:
            if attempt == tries:
                raise
            log.warning("connection problem (try %d of %d), waiting 60 s: %s",
                        attempt, tries, e)
            time.sleep(60)


def download_asf(scene, target):
    import asf_search as asf
    if scene["source"] != "asf":  # per-scene fallback: same product name at ASF
        hit = asf.product_search(f"{scene['name']}-SLC")[0]
        scene.update(source="asf", url=hit.properties["url"],
                     md5=hit.properties.get("md5sum"))
    session = asf.ASFSession().auth_with_creds(
        os.environ["EARTHDATA_USER"], os.environ["EARTHDATA_PASSWORD"])
    asf.download_url(scene["url"], path=str(target.parent),
                     filename=target.name, session=session)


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


def stage_slc(scene, store, work, order, swath, pol, aoi):
    key = f"slc/{scene['name']}.zip"
    if meta := store.staged(key):
        log.info("skip %s (already staged)", scene["name"])
        return meta
    target = work / f"{scene['name']}.zip"
    errors = []
    for source in order:
        if source == "cdse" and scene["source"] != "cdse":
            continue
        try:
            log.info("download %s from %s", scene["name"], source)
            {"cdse": download_cdse, "asf": download_asf}[source](scene, target)
            verify_zip(scene, target)
            break
        except Exception as e:
            log.warning("%s failed: %s", source, e)
            errors.append(f"{source}: {e}")
            target.unlink(missing_ok=True)
    else:
        raise RuntimeError(f"{scene['name']}: {errors}")
    cov = swath_coverage(target, swath, pol, aoi)
    if cov < 0.99:
        log.warning("%s: %s covers only %.0f%% of AOI", scene["name"], swath, 100 * cov)
    meta = store.put(target, key, source=scene["source"], md5=scene["md5"],
                     swath_aoi_coverage=cov)
    target.unlink()  # keep local disk to one scene at a time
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


# ---------------------------------------------------------------- main
def expected_dates(path):
    """Read YYYYMMDD or YYYY-MM-DD dates, e.g. old_run's date.txt."""
    found = re.findall(r"\b(\d{4})-?(\d{2})-?(\d{2})\b", Path(path).read_text())
    return {"-".join(g) for g in found}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bbox", nargs=4, type=float, required=True,
                    metavar=("LONMIN", "LATMIN", "LONMAX", "LATMAX"))
    ap.add_argument("--start", type=date.fromisoformat, required=True)
    ap.add_argument("--end", type=date.fromisoformat, required=True)
    ap.add_argument("--dest", required=True, help="folder or s3://bucket/prefix")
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
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    aoi = box(*a.bbox)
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
    if a.expect:
        want, got = expected_dates(a.expect), {s["start"][:10] for s in stack}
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

    store = Store(a.dest)
    manifest = dict(
        created=datetime.now(timezone.utc).isoformat(), status="running",
        request={k: str(v) if isinstance(v, date) else v for k, v in vars(a).items()},
        reference=ref["name"], reference_method=method, warnings=warnings,
        scenes=[], dem=[], dem_missing=[])
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def save():
        store.fs.makedirs(store.path("manifests"), exist_ok=True)
        store.fs.pipe_file(store.path(f"manifests/{run_id}.json"),
                           json.dumps(manifest, indent=2).encode())

    try:
        orbit_s3, dem_s3 = public_s3("us-west-2"), public_s3("eu-central-1")
        orbit_lists = {}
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
                slc = stage_slc(s, store, work, order, a.swath, a.pol, aoi)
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
