# Fuel Route API

A Django REST API that takes a **start** and **finish** location in the USA and returns:

- the **driving route** between them (GeoJSON geometry, ready to draw on a map),
- the **cost-optimal fuel stops** along the way (assuming a 500-mile range at 10 mpg), and
- the **total fuel cost**, priced from a dataset of ~7,500 US truck-stop fuel prices.

The route is computed with a **single external API call** to OSRM. Fuel prices are loaded into memory once at startup, so each request does the routing call plus pure in-memory geometry — no per-request database or disk access.

---

## Tech stack

| Concern | Choice |
|---|---|
| Web framework | Django + Django REST Framework |
| Routing | [OSRM](https://router.project-osrm.org) public demo server (free, no key) |
| Geocoding (place names) | [Nominatim](https://nominatim.openstreetmap.org) (free, no key) |
| Geometry / nearest-neighbour | NumPy + SciPy `cKDTree` |
| Storage | None at request time — fuel prices live in an in-memory index |

---

## Project structure

```
fuel_api/                 # Django project config
  settings.py             #   tunables: VEHICLE_RANGE_MILES, VEHICLE_MPG, CORRIDOR_MILES, API URLs
  urls.py                 #   mounts the route app under /api/
route/                    # the application
  views.py                #   RouteView — orchestrates the request lifecycle (6 clear steps)
  serializers.py          #   request validation (coordinates OR place names)
  apps.py                 #   loads the fuel index once at startup
  services/               #   all business logic lives here
    geocoding.py          #     place name -> (lat, lon)   via Nominatim (cached)
    routing.py            #     (lat, lon) x2 -> route      via OSRM      (cached)
    fuel_data.py          #     in-memory station index + KDTree
    stops.py              #     the cost-optimal fuel-stop algorithm
  management/commands/
    geocode_fuel_stations.py  # one-time offline job: CSV -> geocoded JSON
  tests.py                # intent-based tests (assert correct cost/stops, not implementation)
data/
  fuel_prices_geocoded.json   # prepared dataset the API loads at startup
```

Concerns are separated cleanly: **views orchestrate**, **serializers validate**, and **services hold the logic**. The view never does geometry or HTTP itself — it calls services and shapes the response.

---

## Request lifecycle

A `POST /api/route/` flows through six steps in `views.py`:

1. **Validate** the body — each endpoint must be a coordinate pair *or* a place name.
2. **Resolve endpoints** to `(lat, lon)` — coordinates are used as-is; place names are geocoded via Nominatim.
3. **Route** — the single OSRM call returns the driving geometry and total distance.
4. **Load the fuel index** — already in memory from startup; just a pointer fetch.
5. **Plan stops** — run the fuel-stop optimization over the route.
6. **Respond** — assemble route + stops + total cost into JSON.

Each step maps a failure to a clear HTTP status (`400` bad input, `502` routing failure, `503` index not loaded, `422` no feasible plan) — nothing fails silently.

---

## How routing works

`services/routing.py` makes one `GET` to OSRM and asks for the geometry as a **polyline6** string rather than GeoJSON. The encoded string carries the *same* vertices but is far smaller than a 30k-element nested JSON array, so the public server builds and ships it noticeably faster. We decode it back into an identical GeoJSON `LineString`, so the response shape is unchanged. A pooled HTTPS session and an `lru_cache` mean a repeated route costs **zero** OSRM calls.

## How fuel-stop optimization works

Given the route polyline and the station index, `services/stops.py` runs a three-phase pipeline:

1. **Corridor filter** — a KDTree query keeps only stations within 5 miles of the route, so the expensive work runs on a handful of candidates instead of all ~3,800 stations.
2. **Project onto route** — each surviving station is snapped to the nearest road segment, giving its **mile-marker** along the route (how far from the start) and its true perpendicular distance (used to tighten the corridor).
3. **Greedy minimum-cost refuel** — walk the route from the start with a full tank. At each step, refuel at the **cheapest station currently in range**, buying only enough to reach the *next* station that is equally cheap or cheaper (or filling the tank if none is). This is the classic minimum-cost gas-station strategy: never buy expensive fuel when a cheaper stop is reachable, and never carry more expensive fuel than needed.

Total cost is the sum of `gallons × price` across the chosen stops, at 10 mpg.

> **Stated assumption:** the vehicle leaves the start with a full tank, treated as a sunk cost. Fuel cost is computed only on miles purchased mid-route. This is the single most price-sensitive assumption in the response.

---

## Why only one external call is needed

- **Routing:** one OSRM call returns everything (geometry + distance). We never re-query it to refine stops — all stop logic is pure geometry on the polyline we already have.
- **Fuel prices:** the CSV is geocoded **once, offline** (`geocode_fuel_stations`) into `data/fuel_prices_geocoded.json`. At runtime that file loads into an in-memory KDTree at startup — never re-read per request.
- **Geocoding:** only needed when an endpoint is given as a *place name*. Pass coordinates directly and the request makes a single OSRM call total.

So the per-request external-call count is: **1** (both endpoints as coordinates), **2** (one place name), or **3** (both place names) — within the assessment's "one ideal, two–three acceptable" budget.

---

## Performance notes

- **Index built once at startup** (`apps.py`), so no request pays to parse the dataset or build the KDTree.
- **KDTree corridor filter** reduces the candidate set from thousands to a handful before any per-segment math runs.
- **Vectorised geometry** — distances and projections use NumPy array ops, not Python loops over stations.
- **polyline6 + pooled session + LRU caches** keep the OSRM round-trip as cheap as possible and make repeats free.

---

## API

### `POST /api/route/`

**Request** — give each endpoint as coordinates or a place name (mixing is allowed):

```json
{ "start": "Dallas, TX", "finish": "Atlanta, GA" }
```
```json
{ "start_lat": 32.78, "start_lon": -96.80,
  "finish_lat": 33.75, "finish_lon": -84.39 }
```

**Response** (abridged):

```json
{
  "start":  { "lat": 32.78, "lon": -96.80 },
  "finish": { "lat": 33.75, "lon": -84.39 },
  "distance_miles": 781.2,
  "duration_seconds": 41520,
  "geometry": { "type": "LineString", "coordinates": [[-96.80, 32.78], ...] },
  "fuel": {
    "vehicle_range_miles": 500.0,
    "vehicle_mpg": 10.0,
    "total_cost_usd": 178.94,
    "total_gallons": 56.4,
    "stops": [
      {
        "name": "WOODSHED OF BIG CABIN", "city": "Big Cabin", "state": "OK",
        "lat": 36.53, "lon": -95.22,
        "price_per_gallon": 3.007,
        "route_mile": 312.5, "gallons": 28.1, "leg_cost_usd": 84.5
      }
    ]
  }
}
```

### Example request

```bash
curl -X POST http://127.0.0.1:8000/api/route/ \
  -H "Content-Type: application/json" \
  -d '{"start": "Dallas, TX", "finish": "Atlanta, GA"}'
```

---

## Setup

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS / Linux

# 2. Install dependencies
pip install -r requirements.txt

# 3. Run the server (data/fuel_prices_geocoded.json is already prepared)
python manage.py runserver
```

The API is then available at `http://127.0.0.1:8000/api/route/`.

### Regenerating the fuel dataset (optional)

The geocoded dataset is committed, so this is **not** required to run the API. To rebuild it from the raw CSV:

```bash
python manage.py geocode_fuel_stations
```

This matches each `(city, state)` against an offline city database first, then falls back to Nominatim at 1 request/second (cached and resumable) for the rest.

---

## Tests

```bash
python manage.py test route
```

Tests assert **intent** — correct cheapest-stop selection, correct totals, off-route stations excluded, and that coordinate input makes zero geocoding calls — not merely whatever the code currently outputs. External services (OSRM/Nominatim) are mocked, so the suite runs offline.

---

## Configuration

All tunables live in `fuel_api/settings.py`:

| Setting | Default | Meaning |
|---|---|---|
| `VEHICLE_RANGE_MILES` | `500.0` | Tank range; forces a stop when exceeded |
| `VEHICLE_MPG` | `10.0` | Fuel economy used to price each leg |
| `CORRIDOR_MILES` | `5.0` | How far off the route a station may be to count |
| `OSRM_BASE_URL` | OSRM demo server | Routing provider |
| `NOMINATIM_BASE_URL` | OSM Nominatim | Geocoding provider |
