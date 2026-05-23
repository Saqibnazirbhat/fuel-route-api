"""
POST /api/route/

Body (either lat/lon, place names, or a mix):
  {"start": "Dallas, TX", "finish": "Atlanta, GA"}
  {"start_lat": 32.78, "start_lon": -96.80,
   "finish_lat": 33.75, "finish_lon": -84.39}

External calls per request:
  - lat/lon both sides:    1  (OSRM)
  - one place name:        2  (Nominatim + OSRM)
  - both place names:      3  (2x Nominatim + OSRM)
All within the assignment's "two or three is acceptable" envelope.

Response: route geometry (GeoJSON LineString), ordered fuel stops with
per-leg gallons and cost, and total cost @ 10 mpg.
"""
from django.conf import settings
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .serializers import RouteRequestSerializer
from .services import fuel_data
from .services.geocoding import geocode, GeocodingError
from .services.routing import fetch_route, RoutingError
from .services.stops import plan_stops, StopPlanError


def _resolve_endpoint(name_key, lat_key, lon_key, data):
    """Turn one endpoint into (lat, lon): use coordinates if given, else geocode."""
    if lat_key in data and lon_key in data:
        return float(data[lat_key]), float(data[lon_key])  # no API call needed
    return geocode(data[name_key])                          # one Nominatim call


class RouteView(APIView):
    def post(self, request):
        # Step 1 -- validate the request body (place names and/or coordinates).
        ser = RouteRequestSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data

        # Step 2 -- resolve both endpoints to coordinates (geocoding only if needed).
        try:
            start_lat, start_lon = _resolve_endpoint(
                'start', 'start_lat', 'start_lon', data)
            finish_lat, finish_lon = _resolve_endpoint(
                'finish', 'finish_lat', 'finish_lon', data)
        except GeocodingError as e:
            return Response({'error': f'geocoding failed: {e}'},
                            status=status.HTTP_400_BAD_REQUEST)

        # Step 3 -- the single OSRM call: driving geometry + total distance.
        try:
            route = fetch_route(start_lat, start_lon, finish_lat, finish_lon)
        except RoutingError as e:
            return Response({'error': f'routing failed: {e}'},
                            status=status.HTTP_502_BAD_GATEWAY)

        # Step 4 -- grab the in-memory fuel index (loaded once at startup).
        try:
            index = fuel_data.get_index()
        except RuntimeError as e:
            return Response({'error': str(e)},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)

        # Step 5 -- compute the cost-optimal fuel stops along this route.
        try:
            plan = plan_stops(index, route.lats, route.lons, route.miles)
        except StopPlanError as e:
            return Response({'error': str(e)},
                            status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        # Step 6 -- shape the JSON response: route + stops + total cost.
        return Response({
            'start': {'lat': start_lat, 'lon': start_lon},
            'finish': {'lat': finish_lat, 'lon': finish_lon},
            'distance_miles': round(route.miles, 2),
            'duration_seconds': round(route.duration_s, 0),
            'geometry': route.geometry,
            'fuel': {
                'vehicle_range_miles': settings.VEHICLE_RANGE_MILES,
                'vehicle_mpg': settings.VEHICLE_MPG,
                'total_cost_usd': plan.total_cost,
                'total_gallons': plan.total_gallons,
                'stops': [
                    {
                        'opis_id': s.station.opis_id,
                        'name': s.station.name,
                        'city': s.station.city,
                        'state': s.station.state,
                        'lat': s.station.lat,
                        'lon': s.station.lon,
                        'price_per_gallon': s.station.price,
                        'route_mile': round(s.route_mile, 2),
                        'gallons': s.gallons,
                        'leg_cost_usd': s.leg_cost,
                    }
                    for s in plan.stops
                ],
            },
        })
