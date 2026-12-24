import os
import json
import math
import time
import requests

RESORTS_FILE = "resorts.json"
OUT_DIR = "courses"
BATCH_SIZE = 10
HEADERS = {
    "User-Agent": "SkiCourseMapBuilder/1.0 (https://github.com/shimizuishio/ski-auto-update)",
    "Accept": "application/json",
}
OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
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


def fetch_batch(batch):
    parts = []
    for r in batch:
        lat, lon = r["lat"], r["lon"]
        parts.append(f'way["piste:type"="downhill"](around:3500,{lat},{lon});')
        parts.append(
            f'way["aerialway"~"chair_lift|gondola|cable_car|drag_lift|t-bar|platter|mixed_lift"](around:3500,{lat},{lon});'
        )
    query = "[out:json][timeout:45];(" + "".join(parts) + ");out body geom;"

    for url in OVERPASS_URLS:
        for attempt in range(2):
            try:
                res = requests.post(url, data={"data": query}, headers=HEADERS, timeout=55)
                if res.status_code in (429, 504):
                    print(f"  Rate limit/timeout ({res.status_code}) on {url}, waiting...", flush=True)
                    time.sleep(5)
                    continue
                res.raise_for_status()
                return res.json().get("elements", [])
            except Exception as e:
                print(f"  Retry ({url}): {e}", flush=True)
                time.sleep(3)
    return None


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(RESORTS_FILE, "r", encoding="utf-8") as f:
        resorts = json.load(f)

    targets = []
    for r in resorts:
        key = f"{float(r['lat']):.4f}_{float(r['lon']):.4f}"
        out_path = os.path.join(OUT_DIR, f"{key}.json")
        if not os.path.exists(out_path):
            targets.append((r, out_path))

    print(f"Total to fetch: {len(targets)} resorts (batch size: {BATCH_SIZE})", flush=True)

    for i in range(0, len(targets), BATCH_SIZE):
        chunk = targets[i : i + BATCH_SIZE]
        batch_resorts = [r for r, _ in chunk]
        print(f"Batch {i // BATCH_SIZE + 1}/{(len(targets) + BATCH_SIZE - 1) // BATCH_SIZE} ({len(chunk)} resorts)...", flush=True)

        elements = fetch_batch(batch_resorts)
        if elements is None:
            print("  -> Batch failed, skipping.", flush=True)
            continue

        parsed_feats = []
        for el in elements:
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
            mid = coords[len(coords) // 2]
            parsed_feats.append((
                mid,
                {
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": coords},
                    "properties": {
                        "kind": "lift" if is_lift else "piste",
                        "diff": "" if is_lift else map_diff(tags.get("piste:difficulty")),
                        "name": nm,
                        "len": line_len_m(coords),
                    },
                },
            ))

        for r, out_path in chunk:
            r_pt = [float(r["lon"]), float(r["lat"])]
            r_feats = [feat for mid, feat in parsed_feats if dist_m(r_pt, mid) <= 3800]
            fc = {"type": "FeatureCollection", "features": r_feats}
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(fc, f, ensure_ascii=False, separators=(",", ":"))
            print(f"  -> {r['name']}: {len(r_feats)} features", flush=True)

        time.sleep(3)


if __name__ == "__main__":
    main()
