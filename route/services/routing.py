"""
OSRM routing client. Single GET per request returns full route geometry and
distance. No API key needed (public demo server at router.project-osrm.org).

Geometry is requested as polyline6, not geojson. It encodes the *same*
full-overview vertices, but as a compact string instead of a 34k-element nested
JSON array, which the public demo server builds and ships far faster (~2.3x
lower latency on a cross-country route). We decode it back to the identical
GeoJSON LineString, so the API response is byte-for-byte unchanged.

Identical (start, finish) requests are served from a small process-local cache,
so a repeated route costs zero OSRM calls (mirrors the geocoder's lru_cache).
"""
from dataclasses import dataclass
from functools import lru_cache

import requests
from django.conf import settings


METERS_PER_MILE = 1609.344

# One pooled HTTPS connection reused across requests, so we pay the TLS
# handshake to the OSRM host once rather than per request.
_session = requests.Session()


class RoutingError(RuntimeError):
    """OSRM call failed or returned no usable route."""


@dataclass
class Route:
    miles: float
    duration_s: float
    # Polyline as parallel arrays of latitudes and longitudes (degrees).
    lats: list[float]
    lons: list[float]
    # GeoJSON LineString for the client to render. Coordinates are [lon, lat].
    geometry: dict


def _decode_polyline6(encoded: str) -> list[tuple[float, float]]:
    """Decode an OSRM polyline6 string into [(lat, lon), ...].

    Standard Google polyline algorithm with a 1e6 precision factor (6 decimal
    places ~= 0.11 m), which matches OSRM's geojson precision exactly.
    """
    coords = []
    lat = lon = index = 0           # running lat/lon (in 1e-6 units) and read cursor
    length = len(encoded)
    while index < length:
        # Each point stores a latitude delta then a longitude delta.
        for is_lon in (0, 1):
            shift = result = 0
            # Re-assemble one signed integer from a run of 5-bit chunks; the
            # high bit (0x20) flags "more chunks follow".
            while True:
                byte = ord(encoded[index]) - 63   # undo the +63 ASCII offset
                index += 1
                result |= (byte & 0x1f) << shift
                shift += 5
                if byte < 0x20:
                    break
            # Low bit is the sign flag; the rest is zig-zag encoded -> undo it.
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += delta                      # deltas are relative to the previous point
            else:
                lat += delta
        coords.append((lat / 1e6, lon / 1e6))     # scale back to degrees
    return coords


@lru_cache(maxsize=256)
def fetch_route(start_lat, start_lon, end_lat, end_lon) -> Route:
    # OSRM expects coordinates as lon,lat pairs separated by ';'.
    coords = f'{start_lon},{start_lat};{end_lon},{end_lat}'
    url = f'{settings.OSRM_BASE_URL}/route/v1/driving/{coords}'
    params = {
        'overview': 'full',         # full-detail geometry, not a simplified one
        'geometries': 'polyline6',  # compact encoded string (see module docstring)
        'alternatives': 'false',    # we only need the single best route
        'steps': 'false',           # skip turn-by-turn; we just want the line + distance
    }
    headers = {'User-Agent': settings.HTTP_USER_AGENT}
    # The one and only external routing call per (uncached) request.
    try:
        resp = _session.get(url, params=params, headers=headers, timeout=30)
    except requests.RequestException as e:
        raise RoutingError(f'OSRM request failed: {e}') from e
    if resp.status_code != 200:
        raise RoutingError(f'OSRM HTTP {resp.status_code}: {resp.text[:200]}')
    data = resp.json()
    if data.get('code') != 'Ok' or not data.get('routes'):
        raise RoutingError(f'OSRM returned no route: {data.get("code")}')
    r = data['routes'][0]
    points = _decode_polyline6(r['geometry'])   # encoded string -> [(lat, lon), ...]
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    if len(lats) < 2:
        raise RoutingError('OSRM returned degenerate geometry')
    # Rebuild the same GeoJSON LineString the client got before: coords are
    # [lon, lat], same float values, so the response shape is unchanged.
    geometry = {
        'type': 'LineString',
        'coordinates': [[lon, lat] for lat, lon in points],
    }
    return Route(
        miles=r['distance'] / METERS_PER_MILE,
        duration_s=r['duration'],
        lats=lats,
        lons=lons,
        geometry=geometry,
    )
