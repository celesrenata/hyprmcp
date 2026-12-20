"""Screenshots via grim, with geometry metadata for coordinate mapping.

Design notes (division of labour with ``computer-use-linux``):

- This server owns *what* to capture (monitor/window/region, derived from
  Hyprland geometry) and returns a **file path** plus the exact screen-space
  rectangle and scale factors, so a vision model can map image pixels back to
  screen coordinates. It never inlines base64 by default (env
  ``HYPRMCP_SCREENSHOT=inline`` opts in for clients that cannot read files).
- Clicks/scrolls are left to ``computer-use-linux`` (ydotool/uinput/portal).
  Positioning is done with Hyprland's native cursor move dispatcher, which is
  pixel-exact on multi-monitor layouts.

Capture strategy:

- **Monitor**: ``grim -o <name>`` captures the output's framebuffer. On
  rotated/transformed outputs the framebuffer is the *pre-transform*
  resolution, so the mapping accounts for the transform.
- **Window**: Hyprland does not expose the foreign-toplevel protocol that
  ``grim -T`` requires, so windows are captured by cropping the window's
  geometry from its monitor (``grim -o <monitor> -g <x,y WxH>``). The crop
  region is expressed in monitor-local coordinates and the mapping converts
  back to global logical coordinates.
- **Region**: ``grim -g`` in global logical coordinates.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .ipc import HyprMCPError, hyprctl_json

DEFAULT_DIR = Path(tempfile.gettempdir()) / "hyprmcp-shots"

# Hyprland transform enum -> (swaps_axes, rotates_90)
_TRANSFORMS = {
    0: (False, 0),
    1: (True, 90),
    2: (False, 180),
    3: (True, 270),
    4: (True, 90),   # flipped
    5: (False, 270), # flipped 90
    6: (False, 180), # flipped 180
    7: (True, 0),    # flipped 270
}


class ScreenshotError(HyprMCPError):
    code = "E_SCREENSHOT"


@dataclass
class Capture:
    path: Path
    image_width: int
    image_height: int
    screen_x: int  # top-left of captured region in global logical coords
    screen_y: int
    screen_width: int
    screen_height: int
    scale: float  # image px per screen px (1.0 = native)
    monitor: str | None = None
    transform: int = 0

    def mapping(self) -> str:
        base = (
            f"This {self.image_width}x{self.image_height} image covers screen region "
            f"starting at absolute ({self.screen_x}, {self.screen_y}), "
            f"native size {self.screen_width}x{self.screen_height}."
        )
        if self.transform in (1, 3, 4, 5, 7):
            base += (
                f" NOTE: monitor {self.monitor!r} is rotated (transform={self.transform}), "
                "so image axes are swapped relative to screen axes. "
                "For transform 1/4: screen_x = screen_region.x + image_y * scale; "
                "screen_y = screen_region.y + image_x * scale. "
                "For transform 3/5: screen_x = screen_region.x + (screen_height - image_y * scale); "
                "screen_y = screen_region.y + (screen_width - image_x * scale)."
            )
        else:
            base += (
                f" To convert image coordinates to absolute screen coordinates: "
                f"screen_x = image_x * {self.scale:.4f} + {self.screen_x}; "
                f"screen_y = image_y * {self.scale:.4f} + {self.screen_y}"
            )
        return base


def _grim_geometry(x: int, y: int, w: int, h: int) -> str:
    return f"{x},{y} {w}x{h}"


def _probe_image_size(path: Path) -> tuple[int, int]:
    import struct

    data = path.read_bytes()
    if data[1:4] == b"PNG":
        # IHDR: width/height are big-endian uint32 at bytes 16..24.
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    # JPEG: scan for SOF marker.
    i = 2
    while i < len(data) - 9:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            import struct

            h, w = struct.unpack(">HH", data[i + 5 : i + 9])
            return int(w), int(h)
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2 : i + 4], "big")
        i += 2 + length
    raise ScreenshotError("Could not determine image dimensions of capture.", code="E_IMAGE_PROBE")


def _monitor_by_name(name: str | None) -> dict:
    monitors = hyprctl_json("monitors", "-j") or []
    active = [m for m in monitors if not m.get("disabled")]
    if not active:
        raise ScreenshotError("No enabled monitors.", code="E_NO_MONITOR")
    if name is None:
        for m in active:
            if m.get("focused"):
                return m
        return active[0]
    for m in active:
        if m.get("name") == name:
            return m
    raise ScreenshotError(
        f"No enabled monitor named {name!r}.",
        hint=f"Available: {', '.join(m.get('name', '?') for m in active)}",
        code="E_NO_MONITOR",
    )


def _monitor_by_id_or_name(ident) -> dict:
    """Resolve a monitor by id (int, as reported on clients) or by name."""
    monitors = hyprctl_json("monitors", "-j") or []
    active = [m for m in monitors if not m.get("disabled")]
    if not active:
        raise ScreenshotError("No enabled monitors.", code="E_NO_MONITOR")
    if isinstance(ident, int):
        for m in active:
            if m.get("id") == ident:
                return m
    if isinstance(ident, str):
        for m in active:
            if m.get("name") == ident:
                return m
    # Fall back to focused monitor.
    for m in active:
        if m.get("focused"):
            return m
    return active[0]


def _find_client(window: str) -> dict:
    clients = hyprctl_json("clients", "-j") or []
    target = None
    wl = window.lower()
    for c in clients:
        if str(c.get("address", "")).lower() == wl:
            target = c
            break
    if target is None:
        raise ScreenshotError(
            f"No window with address/selector {window!r}.",
            hint="Use hypr_list_windows or hypr_get_window to find a valid address.",
            code="E_NO_WINDOW",
        )
    return target


def capture(
    *,
    monitor: str | None = None,
    window: str | None = None,
    region: tuple[int, int, int, int] | None = None,
    scale: float | None = None,
    out_path: Path | None = None,
    jpeg_quality: int | None = None,
) -> Capture:
    """Capture screen content with grim. Exactly one of monitor/window/region."""
    grim = shutil.which("grim")
    if not grim:
        raise ScreenshotError(
            "grim not found on PATH.",
            hint="Install grim (package: grim) to use screenshots.",
            code="E_NO_GRIM",
        )

    specified = sum(1 for v in (monitor, window, region) if v is not None)
    if specified != 1:
        raise ScreenshotError("Specify exactly one of monitor, window, or region.")

    if out_path is None:
        DEFAULT_DIR.mkdir(parents=True, exist_ok=True)
        ext = "jpg" if jpeg_quality else "png"
        out_path = DEFAULT_DIR / f"shot-{int(time.time() * 1000)}.{ext}"

    cmd = [grim]
    if scale is not None:
        cmd += ["-s", str(scale)]
    if jpeg_quality:
        cmd += ["-t", "jpeg", "-q", str(jpeg_quality)]

    if window is not None:
        client = _find_client(window)
        mon = _monitor_by_id_or_name(client.get("monitor"))
        x, y = client.get("at") or [0, 0]
        w, h = client.get("size") or [0, 0]
        if w <= 0 or h <= 0:
            raise ScreenshotError(
                f"Window {window!r} has no geometry (hidden/unmapped?).",
                code="E_NO_GEOMETRY",
            )
        # grim -o and -g are mutually exclusive, and -T needs the
        # foreign-toplevel protocol Hyprland doesn't expose. So: capture the
        # window's monitor, then crop the window rect out with the stdlib
        # PNG cropper. Coordinates are global logical; the monitor capture
        # starts at the monitor's origin, so subtract it.
        cmd += ["-o", mon["name"]]
        cmd.append(str(out_path))
        cap_scale = scale or 1.0
        transform = int(mon.get("transform", 0))
        mon_x, mon_y = int(mon.get("x", 0)), int(mon.get("y", 0))
        mon_w, mon_h = int(mon.get("width", 0)), int(mon.get("height", 0))
        # Capture covers the monitor's logical region; _finish will derive
        # the effective image scale from the produced image.
        cap = _finish(
            cmd, out_path, (mon_x, mon_y, mon_w, mon_h), cap_scale,
            mon["name"], transform,
        )
        # Crop the window rect (in global logical coords) out of the monitor
        # capture. Image px = (global - monitor_origin) * scale.
        try:
            _crop_png(
                cap.path,
                int((x - mon_x) * cap.scale),
                int((y - mon_y) * cap.scale),
                int(w * cap.scale),
                int(h * cap.scale),
            )
            cap.image_width, cap.image_height = _probe_image_size(cap.path)
            # After cropping, the image covers exactly the window rect.
            cap.screen_x, cap.screen_y = int(x), int(y)
            cap.screen_width, cap.screen_height = int(w), int(h)
            cap.scale = cap_scale
        except Exception:
            # Cropping is best-effort; keep the full monitor capture.
            cap.image_width, cap.image_height = _probe_image_size(cap.path)
        return cap

    if region is not None:
        x, y, w, h = region
        if w <= 0 or h <= 0:
            raise ScreenshotError("Region must have positive width and height.")
        cmd += ["-g", _grim_geometry(int(x), int(y), int(w), int(h))]
        cmd.append(str(out_path))
        cap_region = (int(x), int(y), int(w), int(h))
        # Determine which monitor the region is mostly on, for transform info.
        mon = _monitor_at(int(x), int(y))
        transform = int(mon.get("transform", 0)) if mon else 0
        return _finish(
            cmd, out_path, cap_region, scale or 1.0,
            mon["name"] if mon else None, transform,
        )

    # monitor
    mon = _monitor_by_name(monitor)
    cmd += ["-o", mon["name"]]
    cmd.append(str(out_path))
    # On a transformed output, grim captures the pre-transform framebuffer,
    # whose axes are swapped relative to the logical geometry. We report the
    # logical region; _finish derives the effective scale from the image.
    logical_w = int(mon.get("width", 0))
    logical_h = int(mon.get("height", 0))
    cap_region = (int(mon.get("x", 0)), int(mon.get("y", 0)), logical_w, logical_h)
    transform = int(mon.get("transform", 0))
    return _finish(
        cmd, out_path, cap_region, scale or 1.0, mon["name"], transform,
    )


def _monitor_at(x: int, y: int) -> dict | None:
    monitors = hyprctl_json("monitors", "-j") or []
    for m in monitors:
        if m.get("disabled"):
            continue
        mx, my = m.get("x", 0), m.get("y", 0)
        mw, mh = m.get("width", 0), m.get("height", 0)
        if mx <= x < mx + mw and my <= y < my + mh:
            return m
    return None


def _finish(
    cmd: list[str],
    out_path: Path,
    cap_region: tuple[int, int, int, int],
    cap_scale: float,
    monitor_name: str | None,
    transform: int,
) -> Capture:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        raise ScreenshotError("grim timed out.", code="E_TIMEOUT")
    if result.returncode != 0 or not out_path.exists():
        raise ScreenshotError(
            f"grim failed: {(result.stderr or result.stdout).strip() or 'no output file'}",
            hint="Check that the compositor is running and grim works manually.",
            code="E_GRIM",
        )

    img_w, img_h = _probe_image_size(out_path)

    # Derive the effective scale from the captured image versus the reported
    # logical region. This handles both user-requested downscaling (grim -s)
    # and rotated/transformed outputs where the framebuffer axes are swapped.
    lw, lh = cap_region[2], cap_region[3]
    effective_scale = cap_scale
    if img_w > 0 and lw > 0:
        if transform in (1, 3, 4, 5, 7):
            # Framebuffer axes swapped: image width spans logical height.
            if lh > 0:
                effective_scale = img_w / lh
        else:
            effective_scale = img_w / lw
    return Capture(
        path=out_path,
        image_width=img_w,
        image_height=img_h,
        screen_x=cap_region[0],
        screen_y=cap_region[1],
        screen_width=cap_region[2],
        screen_height=cap_region[3],
        scale=effective_scale if effective_scale else 1.0,
        monitor=monitor_name,
        transform=transform,
    )


def _crop_png(path: Path, x: int, y: int, w: int, h: int) -> None:
    """Crop a PNG in-place using only stdlib (zlib + struct).

    Handles 8-bit RGB/RGBA, non-interlaced PNGs (what grim produces).
    Raises on unsupported formats; callers treat cropping as best-effort.
    """
    import struct
    import zlib

    data = path.read_bytes()
    if data[1:4] != b"PNG":
        raise ScreenshotError("crop only supports PNG output.", code="E_CROP")

    # Parse chunks.
    pos = 8
    ihdr = None
    idat = b""
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        if ctype == b"IHDR":
            ihdr = cdata
        elif ctype == b"IDAT":
            idat += cdata
        pos += 12 + length

    if ihdr is None:
        raise ScreenshotError("PNG missing IHDR.", code="E_CROP")
    width, height, bit_depth, color_type, compression, filter, interlace = struct.unpack(
        ">IIBBBBB", ihdr
    )
    if interlace != 0:
        raise ScreenshotError("Interlaced PNG not supported for crop.", code="E_CROP")
    if bit_depth != 8:
        raise ScreenshotError(f"Only 8-bit PNG supported for crop (got {bit_depth}).", code="E_CROP")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        raise ScreenshotError(f"Unsupported color type {color_type}.", code="E_CROP")

    raw = zlib.decompress(idat)
    stride = width * channels
    # Un-filter scanlines.
    pixels = bytearray()
    prev = bytearray(stride)
    offset = 0
    for _ in range(height):
        filter_type = raw[offset]
        offset += 1
        line = bytearray(raw[offset : offset + stride])
        offset += stride
        if filter_type == 1:  # Sub
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = line[i - channels] if i >= channels else 0
                up = prev[i]
                upleft = prev[i - channels] if i >= channels else 0
                p = left + up - upleft
                pa, pb, pc = abs(p - left), abs(p - up), abs(p - upleft)
                if pa <= pb and pa <= pc:
                    pred = left
                elif pb <= pc:
                    pred = up
                else:
                    pred = upleft
                line[i] = (line[i] + pred) & 0xFF
        pixels += line
        prev = line

    # Crop.
    x = max(0, min(x, width - 1))
    y = max(0, min(y, height - 1))
    w = max(1, min(w, width - x))
    h = max(1, min(h, height - y))
    cropped = bytearray()
    for row in range(y, y + h):
        start = row * stride + x * channels
        cropped += pixels[start : start + w * channels]

    # Re-encode as PNG (filter 0 for simplicity).
    new_ihdr = struct.pack(">IIBBBBB", w, h, bit_depth, color_type, 0, 0, 0)
    raw_out = bytearray()
    row_stride = w * channels
    for row in range(h):
        raw_out.append(0)  # filter none
        raw_out += cropped[row * row_stride : (row + 1) * row_stride]
    compressed = zlib.compress(bytes(raw_out), 6)

    def chunk(ctype: bytes, cdata: bytes) -> bytes:
        return (
            struct.pack(">I", len(cdata))
            + ctype
            + cdata
            + struct.pack(">I", zlib.crc32(ctype + cdata) & 0xFFFFFFFF)
        )

    out = b"\x89PNG\r\n\x1a\n"
    out += chunk(b"IHDR", new_ihdr)
    out += chunk(b"IDAT", compressed)
    out += chunk(b"IEND", b"")
    path.write_bytes(out)


def save_to_clipboard(path: Path) -> None:
    """Copy an image file to the Wayland clipboard (best-effort)."""
    wl_copy = shutil.which("wl-copy")
    if not wl_copy:
        raise ScreenshotError("wl-copy not found; cannot copy to clipboard.", code="E_NO_WLCOPY")
    subprocess.run([wl_copy, "--type", "image/png", "--file", str(path)], check=True, timeout=10)