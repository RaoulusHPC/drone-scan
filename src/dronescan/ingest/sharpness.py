# SPDX-License-Identifier: AGPL-3.0-or-later
"""Image measures on small grey frames: sharpness, exposure and similarity (numpy, CPU)."""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

Gray = NDArray[np.uint8]
Thumbnail = NDArray[np.float32]

_FLAT_STD = 0.5  # grey levels; below this a thumbnail carries no usable structure


def laplacian_variance(frame: Gray) -> float:
    """Variance of the 4-neighbour Laplacian; high for sharp, low for blurred frames."""
    data = frame.astype(np.float32)
    laplacian = (
        4 * data[1:-1, 1:-1] - data[:-2, 1:-1] - data[2:, 1:-1] - data[1:-1, :-2] - data[1:-1, 2:]
    )
    return float(laplacian.var())


def brightness(frame: Gray) -> float:
    """Mean grey level (0..255); low = underexposed, high = overexposed (KAN-34)."""
    return float(frame.astype(np.float32).mean())


def thumbnail(frame: Gray, long_edge: int) -> Thumbnail:
    """Block average; suppresses sensor noise so that similarity reflects the view."""
    block = max(1, max(frame.shape) // long_edge)
    rows, cols = max(1, frame.shape[0] // block), max(1, frame.shape[1] // block)
    block_rows, block_cols = frame.shape[0] // rows, frame.shape[1] // cols
    cropped = frame[: rows * block_rows, : cols * block_cols].astype(np.float32)
    blocks = cropped.reshape(rows, block_rows, cols, block_cols)
    return blocks.mean(axis=(1, 3), dtype=np.float32)


def similarity(first: Thumbnail, second: Thumbnail) -> float:
    """Normalised cross-correlation in [-1, 1]; 1 = same view (exposure does not matter).

    Two structureless views (e.g. a plain wall) are the same; a structureless and a
    structured one are not.
    """
    flat = (float(first.std()) < _FLAT_STD, float(second.std()) < _FLAT_STD)
    if any(flat):
        return 1.0 if all(flat) else 0.0
    a, b = first - first.mean(), second - second.mean()
    return float((a * b).sum() / np.sqrt((a * a).sum() * (b * b).sum()))


def _box_sum(data: NDArray[np.float64], radius: int) -> NDArray[np.float64]:
    """Sum over a (2r+1)² window for every pixel whose window lies inside the image.

    float64: the running sums get large, float32 would lose the small differences.
    """
    size = 2 * radius + 1
    cumulative = np.pad(data, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    total: NDArray[np.float64] = (
        cumulative[size:, size:]
        - cumulative[:-size, size:]
        - cumulative[size:, :-size]
        + cumulative[:-size, :-size]
    )
    return total


def texture_ratio(frame: Gray, cell_px: int, min_response: float) -> float:
    """Share of grid cells (``cell_px`` square) that contain at least one corner (KAN-99).

    Corner strength is the smaller eigenvalue of the structure tensor over a 5x5 window
    (Shi-Tomasi), in grey levels² per pixel: high only where the image changes in two
    directions, so a plain wall or a single straight edge counts as no texture. This is what
    SIFT/COLMAP needs to find and match features.
    """
    data = frame.astype(np.float64)
    gx = (data[1:-1, 2:] - data[1:-1, :-2]) / 2
    gy = (data[2:, 1:-1] - data[:-2, 1:-1]) / 2
    area = 25.0
    sxx = _box_sum(gx * gx, 2) / area
    syy = _box_sum(gy * gy, 2) / area
    sxy = _box_sum(gx * gy, 2) / area
    response = (sxx + syy) / 2 - np.sqrt(((sxx - syy) / 2) ** 2 + sxy**2)
    rows, cols = response.shape[0] // cell_px, response.shape[1] // cell_px
    if rows == 0 or cols == 0:
        return 0.0
    cells = response[: rows * cell_px, : cols * cell_px].reshape(rows, cell_px, cols, cell_px)
    return float((cells.max(axis=(1, 3)) >= min_response).mean())
