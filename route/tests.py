"""
Intent-based tests (CLAUDE.md rule 9). Assert *what should happen* in each
scenario, not that the code matches its own current output.

We test the algorithm/index in isolation (no network) and the view with the
external OSRM/Nominatim/CSV calls patched out.
"""
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from .services.fuel_data import FuelIndex, Station, set_index
from .services.routing import Route
from .services.stops import (
    StopPlanError,
    _greedy_min_cost,
    plan_stops,
)


def S(opis_id, name, city, state, lat, lon, price):
    return Station(
        opis_id=opis_id, name=name, address='', city=city, state=state,
        price=price, lat=lat, lon=lon,
    )


class GreedyMinCostTests(TestCase):
    def test_route_within_tank_costs_zero(self):
        plan = _greedy_min_cost([], total_miles=300, tank_miles=500, mpg=10)
        self.assertEqual(plan.stops, [])
        self.assertEqual(plan.total_cost, 0)

    def test_picks_cheapest_reachable_then_fills(self):
        along = [(20.0, S('1', 'A', '', '', 0, 0, 1.0)),
                 (80.0, S('2', 'B', '', '', 0, 0, 2.0))]
        plan = _greedy_min_cost(along, 180, 100, 10)
        self.assertAlmostEqual(plan.total_cost, 14.0, places=4)
        self.assertEqual([s.station.name for s in plan.stops], ['A', 'B'])

    def test_fills_at_cheap_to_avoid_expensive_downstream(self):
        along = [(30.0, S('1', 'A', '', '', 0, 0, 2.0)),
                 (80.0, S('2', 'B', '', '', 0, 0, 1.0)),
                 (150.0, S('3', 'C', '', '', 0, 0, 5.0))]
        plan = _greedy_min_cost(along, 200, 100, 10)
        self.assertAlmostEqual(plan.total_cost, 18.0, places=4)
        self.assertEqual([s.station.name for s in plan.stops], ['B', 'C'])

    def test_unreachable_raises(self):
        along = [(20.0, S('1', 'A', '', '', 0, 0, 1.0)),
                 (600.0, S('2', 'B', '', '', 0, 0, 1.0))]
        with self.assertRaises(StopPlanError):
            _greedy_min_cost(along, 700, 500, 10)

    def test_no_zero_gallon_passthrough_stops(self):
        along = [(30.0, S('1', 'A', '', '', 0, 0, 1.0)),
                 (90.0, S('2', 'B', '', '', 0, 0, 1.0))]
        plan = _greedy_min_cost(along, 180, 100, 10)
        for s in plan.stops:
            self.assertGreater(s.gallons, 0)


class PlanStopsIntegrationTests(TestCase):
    def setUp(self):
        self.poly_lats = [40.0] * 11
        self.poly_lons = [-100.0 + i * 1.0 for i in range(11)]
        self.stations = [
            S('1', 'Cheap',    '', '', 40.05, -97.0, 2.50),
            S('2', 'OnRoute',  '', '', 40.00, -94.0, 3.50),
            S('3', 'OffRoute', '', '', 41.50, -95.0, 1.00),
        ]
        self.index = FuelIndex(self.stations)

    def test_short_route_no_stops(self):
        plan = plan_stops(self.index, self.poly_lats[:3], self.poly_lons[:3],
                          total_miles=120)
        self.assertEqual(plan.stops, [])
        self.assertEqual(plan.total_cost, 0)

    def test_offroute_station_excluded_from_corridor(self):
        with patch('route.services.stops.settings.CORRIDOR_MILES', 10.0):
            plan = plan_stops(self.index, self.poly_lats, self.poly_lons,
                              total_miles=700)
        names = [s.station.name for s in plan.stops]
        self.assertNotIn('OffRoute', names)
        self.assertTrue(any(n in ('Cheap', 'OnRoute') for n in names))


class RouteEndpointTests(TestCase):
    def setUp(self):
        self.poly_lats = [40.0] * 11
        self.poly_lons = [-100.0 + i * 1.0 for i in range(11)]
        idx = FuelIndex([
            S('1', 'Cheap',   'Anytown', 'NE', 40.05, -97.0, 2.50),
            S('2', 'Pricier', 'Anytown', 'IA', 40.00, -94.0, 3.50),
        ])
        set_index(idx)
        self.client = APIClient()

    def test_lat_lon_input_uses_zero_geocoding_calls(self):
        fake_route = Route(
            miles=700.0, duration_s=36000,
            lats=self.poly_lats, lons=self.poly_lons,
            geometry={'type': 'LineString',
                      'coordinates': list(zip(self.poly_lons, self.poly_lats))},
        )
        with patch('route.views.geocode') as mock_geo, \
             patch('route.views.fetch_route', return_value=fake_route) as mock_route:
            resp = self.client.post('/api/route/', {
                'start_lat': 40.0, 'start_lon': -100.0,
                'finish_lat': 40.0, 'finish_lon': -90.0,
            }, format='json')
        self.assertEqual(resp.status_code, 200, resp.data)
        mock_geo.assert_not_called()
        mock_route.assert_called_once()
        body = resp.json()
        self.assertEqual(body['distance_miles'], 700.0)
        self.assertGreater(body['fuel']['total_cost_usd'], 0)
        miles = [s['route_mile'] for s in body['fuel']['stops']]
        self.assertEqual(miles, sorted(miles))

    def test_place_name_input_calls_geocoder_twice(self):
        fake_route = Route(
            miles=200.0, duration_s=10000,
            lats=self.poly_lats[:3], lons=self.poly_lons[:3],
            geometry={'type': 'LineString',
                      'coordinates': list(zip(self.poly_lons[:3],
                                              self.poly_lats[:3]))},
        )
        with patch('route.views.geocode',
                   side_effect=[(40.0, -100.0), (40.0, -98.0)]) as mock_geo, \
             patch('route.views.fetch_route', return_value=fake_route):
            resp = self.client.post('/api/route/', {
                'start': 'A', 'finish': 'B',
            }, format='json')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_geo.call_count, 2)
        self.assertEqual(resp.json()['fuel']['stops'], [])
        self.assertEqual(resp.json()['fuel']['total_cost_usd'], 0)
