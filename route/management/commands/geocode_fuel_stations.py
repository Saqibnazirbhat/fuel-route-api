"""
One-time offline geocoder for the fuel-prices CSV.

Two-pass strategy:
  1. Match unique (City, State) pairs against the geonamescache offline dataset.
  2. For pairs not found offline, fall back to Nominatim with 1 req/sec rate
     limit (per OSM usage policy) and a persistent disk cache so the run is
     resumable. If a (city, state) is still unresolved after Nominatim, the row
     is dropped with a warning -- per CLAUDE.md rule 12 (fail loud), not
     silently fudged.

Output: data/fuel_prices_geocoded.json -- a list of records:
    {opis_id, name, address, city, state, price, lat, lon}
"""
import csv
import json
import time
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

US_STATES = {
    'AL','AK','AZ','AR','CA','CO','CT','DE','FL','GA','HI','ID','IL','IN','IA',
    'KS','KY','LA','ME','MD','MA','MI','MN','MS','MO','MT','NE','NV','NH','NJ',
    'NM','NY','NC','ND','OH','OK','OR','PA','RI','SC','SD','TN','TX','UT','VT',
    'VA','WA','WV','WI','WY','DC',
}

CSV_PATH = Path(settings.BASE_DIR) / 'fuel-prices-for-be-assessment.csv'
OUT_PATH = settings.GEOCODED_FUEL_PATH
CACHE_PATH = Path(settings.DATA_DIR) / 'geocode_cache.json'


def build_offline_index():
    import geonamescache
    gc = geonamescache.GeonamesCache()
    primary = {}
    alt = {}
    for c in gc.get_cities().values():
        if c['countrycode'] != 'US':
            continue
        state = c.get('admin1code', '')
        key = (c['name'].lower(), state)
        if key not in primary:
            primary[key] = (c['latitude'], c['longitude'])
        for name in c.get('alternatenames') or []:
            alt.setdefault((name.lower(), state), (c['latitude'], c['longitude']))
    return primary, alt


def load_cache():
    if CACHE_PATH.exists():
        with CACHE_PATH.open() as f:
            return json.load(f)
    return {}


def save_cache(cache):
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CACHE_PATH.open('w') as f:
        json.dump(cache, f)


def nominatim_lookup(city, state, session):
    params = {
        'city': city,
        'state': state,
        'country': 'United States',
        'format': 'json',
        'limit': 1,
    }
    headers = {'User-Agent': settings.HTTP_USER_AGENT}
    url = f'{settings.NOMINATIM_BASE_URL}/search'
    resp = session.get(url, params=params, headers=headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if not data:
        return None
    return float(data[0]['lat']), float(data[0]['lon'])


class Command(BaseCommand):
    help = 'Geocode unique (City, State) pairs in the fuel-prices CSV.'

    def add_arguments(self, parser):
        parser.add_argument('--no-nominatim', action='store_true',
                            help='Skip Nominatim fallback; offline only.')

    def handle(self, *args, **opts):
        Path(settings.DATA_DIR).mkdir(parents=True, exist_ok=True)

        rows = []
        with CSV_PATH.open(encoding='utf-8') as f:
            for r in csv.DictReader(f):
                state = r['State'].strip()
                if state not in US_STATES:
                    continue
                rows.append({
                    'opis_id': r['OPIS Truckstop ID'].strip(),
                    'name': r['Truckstop Name'].strip(),
                    'address': r['Address'].strip(),
                    'city': r['City'].strip(),
                    'state': state,
                    'price': float(r['Retail Price']),
                })
        self.stdout.write(f'USA fuel rows: {len(rows)}')

        pairs = sorted({(r['city'], r['state']) for r in rows})
        self.stdout.write(f'Unique (city, state) pairs: {len(pairs)}')

        primary, alt = build_offline_index()
        cache = load_cache()
        coords = {}
        unresolved_offline = []
        for city, state in pairs:
            key = f'{city}|{state}'
            if key in cache:
                coords[(city, state)] = tuple(cache[key])
                continue
            hit = primary.get((city.lower(), state)) or alt.get((city.lower(), state))
            if hit:
                coords[(city, state)] = hit
                cache[key] = list(hit)
            else:
                unresolved_offline.append((city, state))
        save_cache(cache)
        self.stdout.write(
            f'Offline hits: {len(coords)}; unresolved: {len(unresolved_offline)}'
        )

        if unresolved_offline and not opts['no_nominatim']:
            self.stdout.write('Falling back to Nominatim (1 req/sec)...')
            session = requests.Session()
            unresolved_after = []
            for i, (city, state) in enumerate(unresolved_offline, 1):
                key = f'{city}|{state}'
                try:
                    latlon = nominatim_lookup(city, state, session)
                except requests.HTTPError as e:
                    self.stderr.write(f'  HTTP error {city}, {state}: {e}')
                    latlon = None
                if latlon is None:
                    unresolved_after.append((city, state))
                else:
                    coords[(city, state)] = latlon
                    cache[key] = list(latlon)
                if i % 25 == 0:
                    save_cache(cache)
                    self.stdout.write(f'  {i}/{len(unresolved_offline)} done')
                time.sleep(1.1)
            save_cache(cache)
            if unresolved_after:
                self.stderr.write(
                    f'Unresolved after Nominatim: {len(unresolved_after)} '
                    f'(rows dropped). Examples: {unresolved_after[:10]}'
                )

        out = []
        dropped = 0
        for r in rows:
            latlon = coords.get((r['city'], r['state']))
            if latlon is None:
                dropped += 1
                continue
            r['lat'] = latlon[0]
            r['lon'] = latlon[1]
            out.append(r)

        OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with OUT_PATH.open('w') as f:
            json.dump(out, f)

        self.stdout.write(self.style.SUCCESS(
            f'Wrote {len(out)} geocoded fuel rows to {OUT_PATH} '
            f'(dropped {dropped} unresolvable rows).'
        ))
