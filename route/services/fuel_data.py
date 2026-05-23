"""
In-memory fuel-station index.

Loaded once at app startup (RouteConfig.ready) so a request never touches disk
or rebuilds an index. Stations are deduped on (lat, lon) keeping the cheapest
price, then indexed by a KDTree on equirectangular-projected coords for fast
"stations near this route polyline" queries.
"""
import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree


EARTH_RADIUS_MI = 3958.7613


@dataclass(frozen=True)
class Station:
    opis_id: str
    name: str
    address: str
    city: str
    state: str
    price: float
    lat: float
    lon: float


class FuelIndex:
    """Holds station arrays + a KDTree in projected coords.

    Projection: equirectangular about the dataset centroid latitude, distances
    in miles. Good enough across CONUS for "is this station within ~5 miles of
    the route polyline" -- well below the 500 mi tank scale.
    """

    def __init__(self, stations: list[Station]):
        if not stations:
            raise RuntimeError('FuelIndex initialized with zero stations')
        self.stations = stations
        # Parallel NumPy arrays of every station's coordinates and price, so
        # geometry runs vectorised instead of looping over dataclasses.
        lats = np.array([s.lat for s in stations], dtype=np.float64)
        lons = np.array([s.lon for s in stations], dtype=np.float64)
        prices = np.array([s.price for s in stations], dtype=np.float64)
        self.lats = lats
        self.lons = lons
        self.prices = prices

        # Anchor the flat-earth projection at the dataset's mean latitude.
        self.lat0 = float(lats.mean())
        self._cos_lat0 = math.cos(math.radians(self.lat0))
        # Build the KDTree once (at startup) so "near the route" queries are fast.
        xy = self._project(lats, lons)
        self.tree = cKDTree(xy)

    def _project(self, lats, lons):
        # Equirectangular projection: lat/lon degrees -> (x, y) in miles.
        # Multiplying longitude by cos(lat0) corrects for meridian convergence.
        x = np.radians(lons) * self._cos_lat0 * EARTH_RADIUS_MI
        y = np.radians(lats) * EARTH_RADIUS_MI
        return np.column_stack([x, y])

    def project_points(self, lats, lons):
        return self._project(np.asarray(lats), np.asarray(lons))

    def near_polyline(self, poly_lats, poly_lons, corridor_miles):
        """Return station indices within corridor_miles of any polyline vertex.

        Approximation: distance to the nearest polyline *vertex*, not the
        nearest polyline *segment*. Provided the polyline is dense enough
        (OSRM returns ~hundreds of vertices for a multi-state route), this is
        within tens of meters of the true segment distance and is much faster.
        """
        # Build a small KDTree over the route's vertices, then ask the station
        # tree which stations fall within corridor_miles of any route vertex.
        poly_xy = self._project(np.asarray(poly_lats), np.asarray(poly_lons))
        poly_tree = cKDTree(poly_xy)
        # query_ball_tree returns, per station, the list of nearby route
        # vertices. We only care whether that list is non-empty ("any hit").
        idxs = self.tree.query_ball_tree(poly_tree, r=corridor_miles)
        return np.array([i for i, hits in enumerate(idxs) if hits], dtype=np.int64)


def _dedupe(records: list[dict]) -> list[Station]:
    """Collapse rows sharing (lat, lon) to a single station -- keep cheapest."""
    # Many CSV rows geocode to the same city centre; keep only the cheapest at
    # each coordinate so the route never "stops twice" at one location.
    bucket: dict[tuple[float, float], dict] = {}
    for r in records:
        key = (round(r['lat'], 5), round(r['lon'], 5))  # ~1 m coordinate bucket
        prev = bucket.get(key)
        if prev is None or r['price'] < prev['price']:
            bucket[key] = r
    return [
        Station(
            opis_id=r['opis_id'],
            name=r['name'],
            address=r['address'],
            city=r['city'],
            state=r['state'],
            price=float(r['price']),
            lat=float(r['lat']),
            lon=float(r['lon']),
        )
        for r in bucket.values()
    ]


def load_index(path: Path) -> FuelIndex:
    if not path.exists():
        raise FileNotFoundError(
            f'Geocoded fuel data not found at {path}. '
            f'Run: python manage.py geocode_fuel_stations'
        )
    with path.open() as f:
        records = json.load(f)
    stations = _dedupe(records)
    return FuelIndex(stations)


# Process-wide singleton: built once at startup, then read by every request.
_INDEX: FuelIndex | None = None


def get_index() -> FuelIndex:
    if _INDEX is None:
        raise RuntimeError('FuelIndex not initialized; AppConfig.ready did not run')
    return _INDEX


def set_index(index: FuelIndex) -> None:
    global _INDEX
    _INDEX = index
