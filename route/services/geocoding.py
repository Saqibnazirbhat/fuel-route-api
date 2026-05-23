"""
Nominatim geocoder for endpoint place-name strings only. Process-local LRU
cache keeps repeat lookups (during a session, or by tests) from costing API
calls. Per OSM usage policy: User-Agent set, requests are infrequent here.
"""
from functools import lru_cache

import requests
from django.conf import settings


class GeocodingError(RuntimeError):
    """Nominatim returned no result or failed."""


# lru_cache: repeat lookups of the same place name return instantly with no
# second network call (caps Nominatim usage during a session and in tests).
@lru_cache(maxsize=512)
def geocode(query: str) -> tuple[float, float]:
    query = query.strip()
    if not query:
        raise GeocodingError('empty query')
    params = {
        'q': query,
        'format': 'json',
        'limit': 1,
        'countrycodes': 'us',
    }
    headers = {'User-Agent': settings.HTTP_USER_AGENT}
    url = f'{settings.NOMINATIM_BASE_URL}/search'
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=15)
    except requests.RequestException as e:
        raise GeocodingError(f'Nominatim request failed: {e}') from e
    if resp.status_code != 200:
        raise GeocodingError(f'Nominatim HTTP {resp.status_code}')
    data = resp.json()
    if not data:
        raise GeocodingError(f'No result for {query!r}')
    return float(data[0]['lat']), float(data[0]['lon'])
