import os
import json
import math
import time
import requests

RESORTS_FILE = "resorts.json"
OUT_DIR = "courses"
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]


def dist_m(a, b):
    R = 6371000
    d_lat = math.radians(b[1] - a[1])
    d_lon = math.radians(b[0] - a[0])
    la1 = math.radians(a[1])
    la2 = math.radians(b[1])
    x = (
        math.sin(d_lat / 2) ** 2
        + math.cos(la1) * math.cos(la2) * math.sin(d_lon / 2) ** 2
    )
    return 2 * R * math.atan2(math.sqrt(x), math.sqrt(1 - x))


def line_len_m(coords):
    return round(sum(dist_m(coords[i - 1], coords[i]) for i in range(1, len(coords))))


def map_diff(d):
    if not d:
        return "intermediate"
    d = d.lower()
    if d in ("novice", "easy"):
        return "beginner"
    if d in ("advanced", "expert", "freeride", "extreme"):
        return "advanced"
    return "intermediate"


def fetch_resort_courses(lat, lon):
    query = (
        "[out:json][timeout:25];"
        f'(way["piste:type"="downhill"](around:3500,{lat},{lon});'
        f'way["aerialway"~"chair_lift|gondola|cable_car|drag_lift|t-bar|platter|mixed_lift"](around:3500,{lat},{lon}););'
        "out body geom;"
    )
    for url in OVERPASS_URLS:
        for attempt in range(3):
            try:
                res = requests.post(url, data={"data": query}, timeout=35)
                if res.status_code in (429, 504):
                    time.sleep(5 * (attempt + 1))
                    continue
                res.raise_for_status()
                data = res.json()
                feats = []
                for el in data.get("elements", []):
                    if el.get("type") != "way" or not el.get("geometry"):
                        continue
                    coords = [[round(pt["lon"], 5), round(pt["lat"], 5)] for pt in el["geometry"]]
                    if len(coords) < 2:
                        continue
                    tags = el.get("tags", {})
                    is_lift = "aerialway" in tags
                    nm = (
                        tags.get("name:ja")
                        or tags.get("name")
                        or tags.get("piste:name")
                        or ("リフト" if is_lift else "コース")
                    )
                    feats.append({
                        "type": "Feature",
                        "geometry": {"type": "LineString", "coordinates": coords},
                        "properties": {
                            "kind": "lift" if is_lift else "piste",
                            "diff": "" if is_lift else map_diff(tags.get("piste:difficulty")),
                            "name": nm,
                            "len": line_len_m(coords),
                        },
                    })
                return {"type": "FeatureCollection", "features": feats}
            except Exception as e:
                print(f"  Retry ({url}): {e}", flush=True)
                time.sleep(3)
    return None


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(RESORTS_FILE, "r", encoding="utf-8") as f:
        resorts = json.load(f)

    for i, r in enumerate(resorts, 1):
        key = f"{float(r['lat']):.4f}_{float(r['lon']):.4f}"
        out_path = os.path.join(OUT_DIR, f"{key}.json")
        if os.path.exists(out_path):
            print(f"[{i}/{len(resorts)}] Skip (exists): {r['name']}", flush=True)
            continue

        print(f"[{i}/{len(resorts)}] Fetching: {r['name']}...", flush=True)
        fc = fetch_resort_courses(r["lat"], r["lon"])
        if fc is not None:
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(fc, f, ensure_ascii=False, separators=(",", ":"))
            print(f"  -> Saved {len(fc['features'])} features", flush=True)
        else:
            print(f"  -> Failed: {r['name']}", flush=True)
        time.sleep(1.5)


if __name__ == "__main__":
    main()
