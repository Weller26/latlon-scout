import re
from collections.abc import Callable
from threading import Lock

import httpx

from app.geodata import (
    GeodataProviderError,
    Location,
    Route,
    RouteMode,
    RouteOptions,
    RouteStep,
    SourceAttribution,
    UnsupportedGeodataFilter,
)

GLOBAL_ROUTING_URL = "https://routing.api.2gis.com/routing/7.0.0/global"
PUBLIC_TRANSIT_URL = "https://routing.api.2gis.com/public_transport/2.0"
TWO_GIS_ATTRIBUTION = SourceAttribution("© 2ГИС", "https://2gis.ru")

_GLOBAL_TRANSPORT = {
    RouteMode.WALKING: "walking",
    RouteMode.DRIVING: "driving",
    RouteMode.CYCLING: "bicycle",
}
_WKT_LINESTRING = re.compile(r"\(([^()]+)\)")


class TwoGISRoutingProvider:
    """Route builder backed by the 2GIS Global Routing and Public Transport APIs."""

    attribution = TWO_GIS_ATTRIBUTION

    def __init__(
        self,
        api_key: str,
        *,
        confirm_request: Callable[[], bool] | None = None,
    ) -> None:
        self._api_key = api_key
        self._confirm_request = confirm_request
        self._confirmation_lock = Lock()

    def build_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        if not self._api_key:
            raise GeodataProviderError("Set 2GIS_API_KEY in .env or the environment.")

        if options.mode == RouteMode.PUBLIC_TRANSIT:
            return self._build_public_transit_route(origin, destination, options)
        if options.mode in _GLOBAL_TRANSPORT:
            return self._build_global_route(origin, destination, options)
        raise UnsupportedGeodataFilter(
            f"The 2GIS provider does not support route mode '{options.mode}'."
        )

    def _confirm_and_post(self, url: str, body: dict) -> object:
        with self._confirmation_lock:
            if self._confirm_request is None or not self._confirm_request():
                raise GeodataProviderError("The 2GIS request was not confirmed.")

        try:
            response = httpx.post(
                url,
                params={"key": self._api_key},
                json=body,
                timeout=15.0,
            )
        except httpx.RequestError:
            raise GeodataProviderError("Could not reach the 2GIS Routing API.") from None

        try:
            payload = response.json()
        except ValueError:
            if not response.is_success:
                raise GeodataProviderError(
                    f"The 2GIS Routing API returned HTTP {response.status_code}."
                ) from None
            raise GeodataProviderError(
                "The 2GIS Routing API returned an unexpected response."
            ) from None

        if not response.is_success:
            detail = _extract_2gis_error(payload)
            suffix = f" ({detail})" if detail else ""
            raise GeodataProviderError(
                f"The 2GIS Routing API returned HTTP {response.status_code}{suffix}."
            )
        return payload

    def _build_global_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        transport = _GLOBAL_TRANSPORT[options.mode]
        body: dict[str, object] = {
            "points": [
                {"type": "stop", "lon": origin.longitude, "lat": origin.latitude},
                {
                    "type": "stop",
                    "lon": destination.longitude,
                    "lat": destination.latitude,
                },
            ],
            "transport": transport,
            "locale": "ru",
            "output": "detailed",
        }
        if options.mode == RouteMode.DRIVING:
            body["route_mode"] = "fastest"
            body["traffic_mode"] = "jam"

        payload = self._confirm_and_post(GLOBAL_ROUTING_URL, body)
        if not isinstance(payload, dict):
            raise GeodataProviderError(
                "The 2GIS Routing API returned an invalid response."
            )
        status = payload.get("status")
        if status and status != "OK":
            detail = _extract_2gis_error(payload) or status
            raise GeodataProviderError(f"2GIS could not build a route: {detail}.")

        results = payload.get("result")
        if not isinstance(results, list) or not results:
            raise GeodataProviderError("2GIS did not return any route options.")

        route_data = results[0]
        if not isinstance(route_data, dict):
            raise GeodataProviderError("The 2GIS route item has an invalid format.")

        geometry: list[Location] = []
        _extend_geometry(geometry, _parse_wkt_field(route_data.get("begin_pedestrian_path")))
        steps: list[RouteStep] = []
        street_names: list[str] = []

        for maneuver in route_data.get("maneuvers") or ():
            if not isinstance(maneuver, dict):
                continue
            out_path = maneuver.get("outcoming_path")
            out_dict = out_path if isinstance(out_path, dict) else {}
            step_points = _parse_wkt_field(out_dict.get("geometry"))
            _extend_geometry(geometry, step_points)

            names = [
                str(name)
                for name in (out_dict.get("names") or ())
                if isinstance(name, str) and name.strip()
            ]
            for name in names:
                if name not in street_names:
                    street_names.append(name)

            instruction = (
                _first_nonempty(
                    maneuver.get("outcoming_path_comment"),
                    maneuver.get("comment"),
                )
                or "Следуйте по маршруту"
            )
            steps.append(
                RouteStep(
                    instruction=instruction,
                    distance_m=max(0, round(float(out_dict.get("distance") or 0))),
                    duration_s=max(0, round(float(out_dict.get("duration") or 0))),
                    street_name=", ".join(names) or None,
                    maneuver_type=(
                        str(maneuver.get("type"))
                        if maneuver.get("type") is not None
                        else None
                    ),
                    transport_mode=transport,
                    location=step_points[0] if step_points else None,
                )
            )

        _extend_geometry(geometry, _parse_wkt_field(route_data.get("end_pedestrian_path")))
        if not geometry:
            geometry = [origin, destination]

        total_distance_m = max(
            0, round(float(route_data.get("total_distance") or 0))
        )
        total_duration_s = max(
            0, round(float(route_data.get("total_duration") or 0))
        )
        summary = ", ".join(street_names[:4]) or "Маршрут 2ГИС"

        return Route(
            provider="2gis",
            mode=options.mode,
            origin=origin,
            destination=destination,
            destination_name=options.destination_name,
            total_distance_m=total_distance_m,
            total_duration_s=total_duration_s,
            summary=summary,
            steps=steps,
            geometry=geometry,
            attribution=self.attribution,
        )

    def _build_public_transit_route(
        self, origin: Location, destination: Location, options: RouteOptions
    ) -> Route:
        body = {
            "source": {
                "point": {"lat": origin.latitude, "lon": origin.longitude}
            },
            "target": {
                "point": {"lat": destination.latitude, "lon": destination.longitude}
            },
            "transport": ["metro", "bus", "trolleybus", "tram", "shuttle_bus"],
            "locale": "ru",
        }
        payload = self._confirm_and_post(PUBLIC_TRANSIT_URL, body)
        if not isinstance(payload, list) or not payload:
            detail = _extract_2gis_error(payload)
            suffix = f": {detail}" if detail else ""
            raise GeodataProviderError(
                f"2GIS did not return any public transit routes{suffix}."
            )

        option = payload[0]
        if not isinstance(option, dict):
            raise GeodataProviderError("The 2GIS transit response has an invalid format.")

        steps: list[RouteStep] = []
        geometry: list[Location] = []
        ride_labels: list[str] = []

        for movement in option.get("movements") or ():
            if not isinstance(movement, dict):
                continue
            move_type = str(movement.get("type") or "transit")
            distance_m = max(0, round(float(movement.get("distance") or 0)))
            moving_s = max(0, round(float(movement.get("moving_duration") or 0)))
            waiting_s = max(0, round(float(movement.get("waiting_duration") or 0)))
            duration_s = moving_s + waiting_s

            move_points = _extract_movement_geometry(movement)
            _extend_geometry(geometry, move_points)

            routes_info = movement.get("routes") or ()
            route_names = [
                str(r.get("name") or r.get("subtype") or move_type)
                for r in routes_info
                if isinstance(r, dict)
            ]
            route_label = ", ".join(dict.fromkeys(route_names)) or None

            platforms = [
                p for p in (movement.get("platforms") or ()) if isinstance(p, dict)
            ]
            from_stop = (
                str(platforms[0].get("name"))
                if platforms and platforms[0].get("name")
                else None
            )
            to_stop = (
                str(platforms[-1].get("name"))
                if len(platforms) >= 2 and platforms[-1].get("name")
                else None
            )

            waypoint = movement.get("waypoint")
            waypoint_comment = (
                str(waypoint.get("comment"))
                if isinstance(waypoint, dict) and waypoint.get("comment")
                else None
            )
            if move_type in ("pedestrian", "walk", "passage", "crossing"):
                instruction = waypoint_comment or "Пройдите пешком до следующей точки."
            else:
                if route_label:
                    ride_labels.append(route_label)
                stop_part = (
                    f" от «{from_stop}» до «{to_stop}»"
                    if from_stop and to_stop
                    else ""
                )
                instruction = (
                    waypoint_comment
                    or f"Поездка ({route_label or move_type}){stop_part}."
                )

            step_loc = move_points[0] if move_points else None
            if step_loc is None and platforms:
                lat, lon = platforms[0].get("lat"), platforms[0].get("lon")
                if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
                    step_loc = Location(latitude=float(lat), longitude=float(lon))

            steps.append(
                RouteStep(
                    instruction=instruction,
                    distance_m=distance_m,
                    duration_s=duration_s,
                    maneuver_type=move_type,
                    transport_mode=move_type,
                    route_name=route_label,
                    from_stop=from_stop,
                    to_stop=to_stop,
                    stop_count=max(0, len(platforms) - 1) if platforms else None,
                    location=step_loc,
                )
            )

        if not geometry:
            geometry = [origin, destination]

        summary = " → ".join(ride_labels) or "Общественный транспорт (2ГИС)"
        return Route(
            provider="2gis",
            mode=RouteMode.PUBLIC_TRANSIT,
            origin=origin,
            destination=destination,
            destination_name=options.destination_name,
            total_distance_m=max(
                0, round(float(option.get("total_distance") or 0))
            ),
            total_duration_s=max(
                0, round(float(option.get("total_duration") or 0))
            ),
            summary=summary,
            steps=steps,
            geometry=geometry,
            attribution=self.attribution,
        )


def _extract_movement_geometry(movement: dict) -> list[Location]:
    points = _parse_wkt_field(movement.get("geometry"))
    if points:
        return points
    for alt in movement.get("alternatives") or ():
        if not isinstance(alt, dict):
            continue
        points = _parse_wkt_field(alt.get("geometry"))
        if points:
            return points
    return []


def _parse_wkt_field(value: object) -> list[Location]:
    if isinstance(value, str):
        return _parse_wkt_linestring(value)
    if isinstance(value, list):
        points: list[Location] = []
        for item in value:
            if isinstance(item, str):
                _extend_geometry(points, _parse_wkt_linestring(item))
            elif isinstance(item, dict):
                _extend_geometry(
                    points,
                    _parse_wkt_field(
                        item.get("selection") or item.get("geometry")
                    ),
                )
        return points
    if isinstance(value, dict):
        return _parse_wkt_field(value.get("selection") or value.get("geometry"))
    return []


def _parse_wkt_linestring(wkt: str) -> list[Location]:
    points: list[Location] = []
    for match in _WKT_LINESTRING.finditer(wkt):
        for pair in match.group(1).split(","):
            parts = pair.strip().split()
            if len(parts) < 2:
                continue
            try:
                lon = float(parts[0])
                lat = float(parts[1])
            except ValueError:
                continue
            if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                points.append(Location(latitude=lat, longitude=lon))
    return points


def _extend_geometry(target: list[Location], addition: list[Location]) -> None:
    for point in addition:
        if not target or target[-1] != point:
            target.append(point)


def _first_nonempty(*values: object) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_2gis_error(payload: object) -> str | None:
    if isinstance(payload, dict):
        for key in ("message", "error", "detail"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        meta = payload.get("meta")
        if isinstance(meta, dict):
            err = meta.get("error")
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                return err["message"].strip()
    return None
