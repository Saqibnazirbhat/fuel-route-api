"""
Stop-selection: given a Route + the FuelIndex, return the cost-optimal
sequence of fuel-up stops under a 500 mi tank @ 10 mpg.

Pipeline:
  1. Corridor filter:    KDTree-prune to stations within CORRIDOR_MILES of any
                         polyline vertex.
  2. Project to route:   for each kept station, compute its distance along the
                         route (mile-marker) by snapping to the nearest
                         polyline segment.
  3. Greedy refuel:      classic O(n log n) minimum-cost-refueling pass. Start
                         with a full tank. At each station look "as far as the
                         tank can carry us" and refuel just enough to reach the
                         next strictly-cheaper station, OR fill the tank if no
                         cheaper station is in reach.

Assumptions in this module:
  * Vehicle starts with a full tank.
  * Tank capacity = settings.VEHICLE_RANGE_MILES at settings.VEHICLE_MPG mpg.
  * Fuel cost is computed only on miles actually purchased mid-route -- the
    starting full tank is treated as a sunk cost (rule 1: this default is the
    one the user approved, but it is the single most price-sensitive
    assumption in the response).
"""
from dataclasses import dataclass

import numpy as np
from django.conf import settings

from .fuel_data import EARTH_RADIUS_MI, FuelIndex, Station


@dataclass
class Stop:
    station: Station
    route_mile: float          # distance along the route at which we stop
    gallons: float             # gallons purchased here
    leg_cost: float            # gallons * price


@dataclass
class StopPlan:
    stops: list[Stop]
    total_cost: float
    total_gallons: float


class StopPlanError(RuntimeError):
    """A stop plan could not be constructed (e.g. gap > tank range)."""


def _cumulative_route_miles(lats, lons, cos_lat0):
    """Per-vertex cumulative distance along the polyline, in miles.

    Equirectangular distance is fine here -- segment lengths are at the
    kilometer scale and we only need a stable ordering + summable totals.
    """
    lat_rad = np.radians(lats)
    lon_rad = np.radians(lons)
    # East-west and north-south leg of each segment, converted to miles.
    # cos_lat0 shrinks longitude degrees to account for meridians converging.
    dx = np.diff(lon_rad) * cos_lat0 * EARTH_RADIUS_MI
    dy = np.diff(lat_rad) * EARTH_RADIUS_MI
    seg = np.hypot(dx, dy)                       # straight-line length of each segment
    # Running total, prefixed with 0 so cum[i] = miles from start to vertex i.
    cum = np.concatenate([[0.0], np.cumsum(seg)])
    return cum


def _project_stations_onto_route(index: FuelIndex, station_idxs,
                                 poly_lats, poly_lons, cum_miles):
    """For each station, return (route_mile, perp_dist) by snapping to the
    nearest *segment* of the polyline.
    """
    # Project everything to flat (x, y) miles so we can do plane geometry.
    poly_xy = index.project_points(poly_lats, poly_lons)        # (N, 2)
    st_xy = index.project_points(
        index.lats[station_idxs], index.lons[station_idxs])     # (M, 2)

    # Treat each consecutive pair of polyline vertices as a segment a->b.
    a = poly_xy[:-1]                                            # segment start points (N-1, 2)
    b = poly_xy[1:]                                             # segment end points   (N-1, 2)
    ab = b - a                                                  # segment direction vectors
    ab_len2 = (ab * ab).sum(axis=1)                             # squared length of each segment
    ab_len2 = np.where(ab_len2 > 1e-12, ab_len2, 1e-12)        # guard against zero-length segments
    seg_len = np.sqrt(ab_len2)                                  # actual segment lengths (miles)

    route_mile = np.empty(len(station_idxs), dtype=np.float64)
    perp_dist = np.empty(len(station_idxs), dtype=np.float64)
    cum_a = cum_miles[:-1]                                      # mile-marker at each segment's start

    # For each station, find which segment it is closest to, then read off how
    # far along the route that point sits (route_mile) and how far off the road
    # the station is (perp_dist).
    for i, p in enumerate(st_xy):
        ap = p - a                                              # vector from each segment start to the station
        # t = how far the station projects along the segment, as a fraction
        # (0 = at start a, 1 = at end b). Clamp so we stay on the segment.
        t = (ap * ab).sum(axis=1) / ab_len2                     # dot(ap, ab) / |ab|^2
        t = np.clip(t, 0.0, 1.0)
        proj = a + ab * t[:, None]                              # closest point on each segment
        d = np.hypot(proj[:, 0] - p[0], proj[:, 1] - p[1])      # station's distance to each segment
        j = int(np.argmin(d))                                   # pick the nearest segment
        # Mile-marker = miles to segment start + the fraction we travelled into it.
        route_mile[i] = cum_a[j] + t[j] * seg_len[j]
        perp_dist[i] = d[j]
    return route_mile, perp_dist


def _greedy_min_cost(stations_along: list[tuple[float, Station]],
                     total_miles: float,
                     tank_miles: float,
                     mpg: float) -> StopPlan:
    """Stations are sorted by route_mile. Returns ordered Stop list + totals."""
    # No candidate stations: fine if we can coast the whole way, else impossible.
    if not stations_along:
        if total_miles <= tank_miles:
            return StopPlan(stops=[], total_cost=0.0, total_gallons=0.0)
        raise StopPlanError(
            f'No fuel stations near route, but route ({total_miles:.0f} mi) '
            f'exceeds tank range ({tank_miles:.0f} mi).'
        )

    miles = [m for m, _ in stations_along]  # mile-marker of each station, ascending
    stops: list[Stop] = []
    pos = 0.0                # current position along the route, in miles
    fuel_miles = tank_miles  # miles of fuel left in the tank; we leave start full
    i = 0                    # index of the first station we have not passed yet
    n = len(stations_along)

    # Keep buying fuel until the tank can carry us all the way to the finish.
    while pos + fuel_miles < total_miles:
        # Collect every station ahead of us that the current tank can reach.
        reachable = []
        j = i
        while j < n and miles[j] <= pos + fuel_miles:
            if miles[j] >= pos:  # only stations ahead of us
                reachable.append(j)
            j += 1

        # Tank would run dry before the next station: route can't be completed.
        if not reachable:
            raise StopPlanError(
                f'Unreachable: tank empty at mile {pos + fuel_miles:.0f} '
                f'with no station in range (next station at mile '
                f'{miles[j]:.0f} if any).' if j < n else
                f'Unreachable: no stations between mile {pos:.0f} and '
                f'destination at mile {total_miles:.0f}.'
            )

        # Refuel at the cheapest station we can reach -- buying expensive fuel
        # now when a cheaper one is in range would only cost us more.
        cheapest_j = min(reachable, key=lambda k: stations_along[k][1].price)
        cheapest_mile, cheapest_st = stations_along[cheapest_j]

        # How much fuel is still in the tank when we roll into that station.
        miles_consumed_to_here = cheapest_mile - pos
        fuel_left_on_arrival = fuel_miles - miles_consumed_to_here

        # Look ahead within one tank for the next station priced at or below
        # this one. If it exists, we only buy enough to coast there and refuel
        # cheaper later; if not, we fill the tank here while it's cheapest.
        target_mile = cheapest_mile + tank_miles
        next_cheaper_mile = None
        k = cheapest_j + 1
        while k < n and miles[k] <= target_mile:
            if stations_along[k][1].price <= cheapest_st.price:
                next_cheaper_mile = miles[k]
                break
            k += 1

        # Decide how much range we want in the tank when we leave this station.
        if total_miles <= target_mile:
            # Finish is within reach -- buy just enough to arrive, no more.
            need_after_fill = total_miles - cheapest_mile
        elif next_cheaper_mile is not None:
            # Buy just enough to coast to the next cheaper-or-equal station.
            need_after_fill = next_cheaper_mile - cheapest_mile
        else:
            need_after_fill = tank_miles  # nothing cheaper ahead: fill the tank

        # Only pay for the shortfall between what we need and what's already in the tank.
        purchase_miles = max(0.0, need_after_fill - fuel_left_on_arrival)
        if purchase_miles > 0:
            gallons = purchase_miles / mpg
            leg_cost = gallons * cheapest_st.price
            stops.append(Stop(
                station=cheapest_st,
                route_mile=cheapest_mile,
                gallons=round(gallons, 4),
                leg_cost=round(leg_cost, 4),
            ))

        # Advance our state to this station and continue the loop.
        pos = cheapest_mile
        fuel_miles = fuel_left_on_arrival + purchase_miles
        i = cheapest_j + 1

    total_cost = round(sum(s.leg_cost for s in stops), 4)
    total_gallons = round(sum(s.gallons for s in stops), 4)
    return StopPlan(stops=stops, total_cost=total_cost, total_gallons=total_gallons)


def plan_stops(index: FuelIndex,
               poly_lats, poly_lons,
               total_miles: float) -> StopPlan:
    """End-to-end: corridor filter -> project -> greedy."""
    # Shortcut: a route within one tank needs no stops and costs nothing.
    if total_miles <= settings.VEHICLE_RANGE_MILES:
        return StopPlan(stops=[], total_cost=0.0, total_gallons=0.0)

    # Phase 1 -- corridor filter: cheap KDTree pass to keep only stations near
    # the route, so the expensive projection runs on a handful, not all ~8k.
    near_idx = index.near_polyline(
        poly_lats, poly_lons, settings.CORRIDOR_MILES)
    if len(near_idx) == 0:
        raise StopPlanError(
            'No fuel stations within corridor of route. '
            'Route requires refueling but has no candidates.'
        )

    # Phase 2 -- project: turn each kept station into a mile-marker along the
    # route plus its true perpendicular distance from the road.
    cum = _cumulative_route_miles(
        np.asarray(poly_lats), np.asarray(poly_lons), index._cos_lat0)
    route_mile, perp = _project_stations_onto_route(
        index, near_idx, poly_lats, poly_lons, cum)

    # Tighten the corridor: the KDTree used distance-to-nearest-vertex, but now
    # we have distance-to-nearest-segment, so re-filter against the real road.
    keep = perp <= settings.CORRIDOR_MILES
    kept_idx = near_idx[keep]
    kept_mile = route_mile[keep]

    # Order surviving stations by how far along the route they are -- the greedy
    # pass needs them sorted to walk the route from start to finish.
    stations = index.stations
    along = sorted(
        ((float(kept_mile[k]), stations[kept_idx[k]]) for k in range(len(kept_idx))),
        key=lambda t: t[0],
    )

    # Phase 3 -- greedy minimum-cost refuelling over the ordered candidates.
    return _greedy_min_cost(
        stations_along=along,
        total_miles=total_miles,
        tank_miles=settings.VEHICLE_RANGE_MILES,
        mpg=settings.VEHICLE_MPG,
    )
