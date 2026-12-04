"""Small color helpers shared by the providers (hex / RGB / CIE xy / HSV / kelvin)."""
import colorsys
import math


def hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        raise ValueError(f"bad color {h!r}, expected #rrggbb")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def rgb_to_hex(r: float, g: float, b: float) -> str:
    return "#%02x%02x%02x" % tuple(max(0, min(255, round(c))) for c in (r, g, b))


# Philips Hue color conversion, as published in Philips' Hue developer docs ("RGB to xy" / "xy to RGB").
# It uses a wide-gamut RGB (D65) matrix instead of sRGB, so saturated colors land on the bulb's own LED
# primaries: pure red (#ff0000) becomes xy (0.7006, 0.2993), which is then clamped to the bulb's gamut
# (its deepest red). The plain sRGB matrix puts red at (0.64, 0.33), inside the gamut, so the bulb mixes
# in its other LEDs and red comes out pinkish.

# Corners (red, green, blue) of the Hue color gamuts. C is current bulbs/strips, B older bulbs, A Living Colors.
GAMUTS = {
    "A": ((0.704, 0.296), (0.2151, 0.7106), (0.138, 0.08)),
    "B": ((0.675, 0.322), (0.409, 0.518), (0.167, 0.04)),
    "C": ((0.6915, 0.3083), (0.17, 0.7), (0.1532, 0.0475)),
}


def _closest_on_segment(p, a, b):
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    t = ((p[0] - ax) * dx + (p[1] - ay) * dy) / (dx * dx + dy * dy)
    t = max(0.0, min(1.0, t))
    return (ax + t * dx, ay + t * dy)


def clamp_to_gamut(xy: tuple[float, float], gamut) -> tuple[float, float]:
    """Nearest point inside the triangle `gamut` ((rx, ry), (gx, gy), (bx, by))."""
    r, g, b = gamut

    def side(p, a, c):
        return (p[0] - c[0]) * (a[1] - c[1]) - (a[0] - c[0]) * (p[1] - c[1])

    d1, d2, d3 = side(xy, r, g), side(xy, g, b), side(xy, b, r)
    if not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0)):
        return xy  # inside
    cands = [_closest_on_segment(xy, r, g), _closest_on_segment(xy, g, b), _closest_on_segment(xy, b, r)]
    return min(cands, key=lambda c: (c[0] - xy[0]) ** 2 + (c[1] - xy[1]) ** 2)


def rgb_to_xy(r: int, g: int, b: int, gamut=None) -> tuple[float, float]:
    """sRGB 0-255 -> CIE xy for a Hue bulb, clamped to `gamut` (default: gamut C)."""
    def lin(c: float) -> float:
        c /= 255
        return ((c + 0.055) / 1.055) ** 2.4 if c > 0.04045 else c / 12.92

    r_, g_, b_ = lin(r), lin(g), lin(b)
    x = r_ * 0.664511 + g_ * 0.154324 + b_ * 0.162028
    y = r_ * 0.283881 + g_ * 0.668433 + b_ * 0.047685
    z = r_ * 0.000088 + g_ * 0.072310 + b_ * 0.986039
    s = x + y + z
    if s == 0:
        return (0.3227, 0.3290)
    xy = clamp_to_gamut((x / s, y / s), gamut or GAMUTS["C"])
    return (round(xy[0], 4), round(xy[1], 4))


def xy_to_hex(x: float, y: float) -> str:
    """Full-brightness sRGB color for a CIE xy point (the inverse of rgb_to_xy, used for UI tinting)."""
    if y <= 0:
        return "#ffffff"
    Y = 1.0
    X = (Y / y) * x
    Z = (Y / y) * (1 - x - y)
    rgb = [
        X * 1.656492 - Y * 0.354851 - Z * 0.255038,
        -X * 0.707196 + Y * 1.655397 + Z * 0.036152,
        X * 0.051713 - Y * 0.121364 + Z * 1.011530,
    ]
    rgb = [max(0.0, c) for c in rgb]
    m = max(rgb) or 1.0
    rgb = [c / m for c in rgb]
    rgb = [1.055 * c ** (1 / 2.4) - 0.055 if c > 0.0031308 else 12.92 * c for c in rgb]
    return rgb_to_hex(*(c * 255 for c in rgb))


def hex_to_hsv(h: str) -> tuple[int, int, int]:
    """Returns (hue 0-360, sat 0-100, value 0-100)."""
    r, g, b = hex_to_rgb(h)
    hh, ss, vv = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    return round(hh * 360) % 360, round(ss * 100), round(vv * 100)


def hsv_to_hex(h: float, s: float, v: float = 100) -> str:
    r, g, b = colorsys.hsv_to_rgb((h % 360) / 360, s / 100, v / 100)
    return rgb_to_hex(r * 255, g * 255, b * 255)


def kelvin_to_hex(k: float) -> str:
    """Approximate color of a black body at k kelvin (Tanner Helland)."""
    t = max(1000, min(40000, k)) / 100
    r = 255 if t <= 66 else 329.698727446 * ((t - 60) ** -0.1332047592)
    g = 99.4708025861 * math.log(t) - 161.1195681661 if t <= 66 else 288.1221695283 * ((t - 60) ** -0.0755148492)
    b = 255 if t >= 66 else (0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307)
    return rgb_to_hex(r, g, b)
