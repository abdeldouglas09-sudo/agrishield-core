"""Geometry helpers: distances, bearings and image-to-ground projection."""

from __future__ import annotations

import math

EARTH_RADIUS_M = 6_371_000.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def destination(lat: float, lon: float, bearing: float, distance_m: float) -> tuple[float, float]:
    """Point reached from (lat, lon) after `distance_m` along `bearing` degrees."""
    d = distance_m / EARTH_RADIUS_M
    b = math.radians(bearing)
    p1 = math.radians(lat)
    l1 = math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540.0) % 360.0 - 180.0


def project_to_ground(
    *,
    cam_lat: float,
    cam_lon: float,
    height_m: float,
    heading_deg: float | None,
    tilt_deg: float,
    hfov_deg: float,
    vfov_deg: float,
    max_range_m: float,
    u: float,
    v: float,
) -> tuple[float, float, float]:
    """Estimate the GPS position of an image point that lies on the ground.

    (u, v) is the normalised image position (0..1, origin top-left) of the
    point where the object touches the ground, i.e. the bottom-centre of its
    box. Assumes flat ground and a pinhole camera.

    Returns (lat, lon, distance_m). When the camera heading is unknown the
    camera position itself is returned with distance 0.
    """
    if heading_deg is None:
        return cam_lat, cam_lon, 0.0

    half_h = math.radians(hfov_deg) / 2
    half_v = math.radians(vfov_deg) / 2
    horiz = math.degrees(math.atan((2 * u - 1) * math.tan(half_h)))
    below_horizon = tilt_deg + math.degrees(math.atan((2 * v - 1) * math.tan(half_v)))

    if below_horizon <= 0.5:
        distance = max_range_m
    else:
        distance = min(max_range_m, max(0.0, height_m) / math.tan(math.radians(below_horizon)))

    lat, lon = destination(cam_lat, cam_lon, (heading_deg + horiz) % 360.0, distance)
    return lat, lon, distance


def object_height_m(
    *,
    height_m: float,
    tilt_deg: float,
    vfov_deg: float,
    max_range_m: float,
    v_top: float,
    v_bottom: float,
) -> float | None:
    """Estimate how tall an object standing on the ground is, in metres.

    The box bottom (v_bottom, 0..1 from the top of the image) gives the ground
    distance d, as in project_to_ground. The ray through the box top then
    crosses the object's vertical line at height  cam_height - d * tan(dep_top).
    Same flat-ground / pinhole assumptions as project_to_ground; also ignores
    lens distortion, which grows toward the image edges.

    Returns None when the estimate would be meaningless: the box bottom is at
    the image edge (animal cut off, ground point unknown), at or above the
    horizon, or beyond max_range_m.
    """
    if v_bottom >= 0.98 or v_top >= v_bottom:
        return None
    t = math.tan(math.radians(vfov_deg) / 2)
    dep_bottom = tilt_deg + math.degrees(math.atan((2 * v_bottom - 1) * t))
    if dep_bottom <= 0.5:
        return None
    distance = max(0.0, height_m) / math.tan(math.radians(dep_bottom))
    if distance > max_range_m:
        return None
    dep_top = tilt_deg + math.degrees(math.atan((2 * v_top - 1) * t))
    return max(0.0, height_m - distance * math.tan(math.radians(dep_top)))
