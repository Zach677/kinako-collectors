"""Pure Python 3.9 stdlib PNG decoder/encoder and Set-of-Mark numbered box renderer."""

from __future__ import annotations

import struct
import zlib
from typing import Dict, List, Protocol, Sequence, Tuple

from kinako_collectors.collectors.ictrl_parser import CollectorBlockedError

MAX_PNG_DIMENSION = 8192
MAX_PNG_PIXELS = 20_000_000

_DIGIT_BITMAPS: Dict[int, Tuple[str, ...]] = {
    1: ("..1..", ".11..", "..1..", "..1..", "..1..", "..1..", ".111."),
    2: (".111.", "1...1", "....1", "..11.", ".1...", "1....", "11111"),
    3: (".111.", "1...1", "....1", "..11.", "....1", "1...1", ".111."),
    4: ("...1.", "..11.", ".1.1.", "1..1.", "11111", "...1.", "...1."),
    5: ("11111", "1....", "1111.", "....1", "....1", "1...1", ".111."),
    6: (".111.", "1....", "1111.", "1...1", "1...1", "1...1", ".111."),
    7: ("11111", "....1", "...1.", "..1..", ".1...", ".1...", ".1..."),
    8: (".111.", "1...1", "1...1", ".111.", "1...1", "1...1", ".111."),
    9: (".111.", "1...1", "1...1", ".1111", "....1", "1...1", ".111."),
}


class _HasFrameAndIndex(Protocol):
    index: int
    frame: object


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode_png_rgb_rgba(png_bytes: bytes) -> Tuple[int, int, int, bytearray]:
    """Decodes an 8-bit non-interlaced RGB (channels=3) or RGBA (channels=4) PNG."""
    if len(png_bytes) < 33 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        raise CollectorBlockedError("invalid_screenshot", "Screenshot is not a valid PNG file.")

    pos = 8
    width = height = bit_depth = color_type = 0
    idat_chunks: List[bytes] = []
    saw_ihdr = False
    saw_iend = False

    while pos + 12 <= len(png_bytes):
        chunk_len, chunk_type = struct.unpack(">I4s", png_bytes[pos : pos + 8])
        pos += 8
        if pos + chunk_len + 4 > len(png_bytes):
            raise CollectorBlockedError("invalid_screenshot", "Truncated PNG chunk.")
        chunk_data = png_bytes[pos : pos + chunk_len]
        stored_crc = struct.unpack(">I", png_bytes[pos + chunk_len : pos + chunk_len + 4])[0]
        computed_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        if stored_crc != computed_crc:
            raise CollectorBlockedError("invalid_screenshot", "Corrupt PNG chunk CRC.")
        pos += chunk_len + 4

        if chunk_type == b"IHDR":
            if chunk_len != 13:
                raise CollectorBlockedError("invalid_screenshot", "Invalid PNG IHDR chunk.")
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            if (
                width < 1
                or height < 1
                or width > MAX_PNG_DIMENSION
                or height > MAX_PNG_DIMENSION
                or width * height > MAX_PNG_PIXELS
                or bit_depth != 8
                or color_type not in (2, 6)
                or comp != 0
                or filt != 0
                or interlace != 0
            ):
                raise CollectorBlockedError("invalid_screenshot", "Unsupported PNG screenshot format.")
            saw_ihdr = True
        elif chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            saw_iend = True
            break

    if not saw_ihdr or not saw_iend or not idat_chunks:
        raise CollectorBlockedError("invalid_screenshot", "Incomplete PNG screenshot stream.")

    channels = 3 if color_type == 2 else 4
    stride = width * channels
    expected_len = height * (1 + stride)
    decompressor = zlib.decompressobj()
    try:
        raw = decompressor.decompress(b"".join(idat_chunks), expected_len + 1)
    except zlib.error as exc:
        raise CollectorBlockedError("invalid_screenshot", f"Corrupt PNG stream: {exc}") from exc
    if len(raw) != expected_len or not decompressor.eof or decompressor.unconsumed_tail:
        raise CollectorBlockedError("invalid_screenshot", "Unexpected or truncated PNG decoded stream.")

    pixels = bytearray(height * stride)
    for row in range(height):
        src_offset = row * (1 + stride)
        ftype = raw[src_offset]
        dst_offset = row * stride
        prev_offset = (row - 1) * stride
        for i in range(stride):
            byte_val = raw[src_offset + 1 + i]
            left = pixels[dst_offset + i - channels] if i >= channels else 0
            up = pixels[prev_offset + i] if row > 0 else 0
            up_left = pixels[prev_offset + i - channels] if (row > 0 and i >= channels) else 0
            if ftype == 0:
                val = byte_val
            elif ftype == 1:
                val = (byte_val + left) & 0xFF
            elif ftype == 2:
                val = (byte_val + up) & 0xFF
            elif ftype == 3:
                val = (byte_val + ((left + up) >> 1)) & 0xFF
            elif ftype == 4:
                val = (byte_val + _paeth_predictor(left, up, up_left)) & 0xFF
            else:
                raise CollectorBlockedError("invalid_screenshot", f"Unknown PNG filter type {ftype}.")
            pixels[dst_offset + i] = val

    return width, height, channels, pixels


def encode_png_rgb_rgba(width: int, height: int, channels: int, pixels: bytes) -> bytes:
    """Encodes an 8-bit RGB/RGBA pixel buffer as a standard filter-0 PNG."""
    color_type = 2 if channels == 3 else 6
    stride = width * channels
    raw = bytearray(height * (1 + stride))
    for row in range(height):
        raw[row * (1 + stride)] = 0
        start = row * stride
        raw[row * (1 + stride) + 1 : (row + 1) * (1 + stride)] = pixels[start : start + stride]

    def make_chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return b"\x89PNG\r\n\x1a\n" + make_chunk(b"IHDR", ihdr) + make_chunk(b"IDAT", idat) + make_chunk(b"IEND", b"")


def _set_pixel(
    pixels: bytearray, width: int, height: int, channels: int, x: int, y: int, rgb: Tuple[int, int, int]
) -> None:
    if 0 <= x < width and 0 <= y < height:
        idx = (y * width + x) * channels
        pixels[idx] = rgb[0]
        pixels[idx + 1] = rgb[1]
        pixels[idx + 2] = rgb[2]
        if channels == 4:
            pixels[idx + 3] = 255


def _draw_rect_outline(
    pixels: bytearray,
    width: int,
    height: int,
    channels: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    thickness: int,
    rgb: Tuple[int, int, int],
) -> None:
    for t in range(thickness):
        for x in range(x0 - t, x1 + t + 1):
            _set_pixel(pixels, width, height, channels, x, y0 - t, rgb)
            _set_pixel(pixels, width, height, channels, x, y1 + t, rgb)
        for y in range(y0 - t, y1 + t + 1):
            _set_pixel(pixels, width, height, channels, x0 - t, y, rgb)
            _set_pixel(pixels, width, height, channels, x1 + t, y, rgb)


def _draw_digit_badge(
    pixels: bytearray,
    width: int,
    height: int,
    channels: int,
    origin_x: int,
    origin_y: int,
    digit: int,
    scale: int,
) -> None:
    glyph = _DIGIT_BITMAPS.get(digit)
    if glyph is None:
        return
    pad = max(2, scale)
    badge_w = 5 * scale + pad * 2
    badge_h = 7 * scale + pad * 2
    bx0 = max(0, min(origin_x, width - badge_w))
    by0 = max(0, min(origin_y, height - badge_h))
    for y in range(by0, by0 + badge_h):
        for x in range(bx0, bx0 + badge_w):
            _set_pixel(pixels, width, height, channels, x, y, (220, 38, 38))
    for row_idx, row_bits in enumerate(glyph):
        for col_idx, bit in enumerate(row_bits):
            if bit != "1":
                continue
            for dy in range(scale):
                for dx in range(scale):
                    _set_pixel(
                        pixels,
                        width,
                        height,
                        channels,
                        bx0 + pad + col_idx * scale + dx,
                        by0 + pad + row_idx * scale + dy,
                        (255, 255, 255),
                    )


def render_set_of_mark_png(
    png_bytes: bytes,
    candidates: Sequence[_HasFrameAndIndex],
    *,
    screen_width: float,
    screen_height: float,
) -> bytes:
    """Draws numbered bounding boxes `[1..K]` onto a PNG screenshot using verified scale ratio."""
    img_w, img_h, channels, pixels = decode_png_rgb_rgba(png_bytes)
    scale_x = img_w / screen_width
    scale_y = img_h / screen_height
    if scale_x < 0.5 or scale_y < 0.5:
        raise CollectorBlockedError("invalid_screenshot", "Screenshot dimensions smaller than logical screen.")
    if abs(scale_x - scale_y) / max(scale_x, scale_y) > 0.05:
        raise CollectorBlockedError(
            "invalid_screenshot",
            f"Screenshot aspect ratio mismatch ({img_w}x{img_h} vs {screen_width}x{screen_height}).",
        )

    thickness = max(2, int(round(scale_x * 1.5)))
    glyph_scale = max(1, int(round(scale_x)))
    for candidate in candidates:
        frame = candidate.frame
        x0 = int(round(frame.x * scale_x))  # type: ignore[attr-defined]
        y0 = int(round(frame.y * scale_y))  # type: ignore[attr-defined]
        x1 = int(round(frame.right * scale_x))  # type: ignore[attr-defined]
        y1 = int(round(frame.bottom * scale_y))  # type: ignore[attr-defined]
        _draw_rect_outline(pixels, img_w, img_h, channels, x0, y0, x1, y1, thickness, (220, 38, 38))
        badge_y = max(0, y0 - (7 * glyph_scale + max(2, glyph_scale) * 2) - 2)
        _draw_digit_badge(pixels, img_w, img_h, channels, x0, badge_y, candidate.index, glyph_scale)

    return encode_png_rgb_rgba(img_w, img_h, channels, bytes(pixels))
