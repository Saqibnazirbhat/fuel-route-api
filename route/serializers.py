"""
Request validation + response shaping for /api/route/.

Two ways to specify each endpoint:
  - {"start_lat": ..., "start_lon": ...}  (no geocoding call)
  - {"start": "Dallas, TX"}               (one Nominatim call per side)

Mixing is allowed -- e.g. lat/lon for the start (cheap) and a name for the
finish.
"""
from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    start = serializers.CharField(required=False, allow_blank=False)
    finish = serializers.CharField(required=False, allow_blank=False)
    start_lat = serializers.FloatField(required=False)
    start_lon = serializers.FloatField(required=False)
    finish_lat = serializers.FloatField(required=False)
    finish_lon = serializers.FloatField(required=False)

    def validate(self, attrs):
        # Each endpoint must be given as a coordinate pair OR a place name.
        start_pair = ('start_lat' in attrs and 'start_lon' in attrs)
        finish_pair = ('finish_lat' in attrs and 'finish_lon' in attrs)
        if not (start_pair or attrs.get('start')):
            raise serializers.ValidationError(
                'Provide either start (place name) or start_lat + start_lon.')
        if not (finish_pair or attrs.get('finish')):
            raise serializers.ValidationError(
                'Provide either finish (place name) or finish_lat + finish_lon.')
        # Reject impossible coordinates before they reach the routing service.
        for k in ('start_lat', 'finish_lat'):
            if k in attrs and not (-90.0 <= attrs[k] <= 90.0):
                raise serializers.ValidationError(f'{k} out of range')
        for k in ('start_lon', 'finish_lon'):
            if k in attrs and not (-180.0 <= attrs[k] <= 180.0):
                raise serializers.ValidationError(f'{k} out of range')
        return attrs
