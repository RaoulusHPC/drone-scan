# SPDX-License-Identifier: AGPL-3.0-or-later
"""Difficult recordings: texture, turning speed and "process anyway" (KAN-99).

Given/When/Then per acceptance criterion; all clips are synthetic (see `tests/test_ingest.py`),
their expected ampel is golden data in ``tests/golden/quality_clips.yaml``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml
from typer.testing import CliRunner

from dronescan.capture.camera import CameraProfile, Intrinsics
from dronescan.cli import app
from dronescan.common.config import load_settings
from dronescan.common.stage import ExitCode
from dronescan.ingest.hints import (
    HINT_DOORWAYS_TWICE,
    HINT_LOW_TEXTURE,
    format_ranges,
    format_time,
    turn_hint,
)
from dronescan.ingest.motion import (
    Shift,
    angular_speed,
    assess_turns,
    field_of_view_deg,
    merge_passages,
    phase_correlation,
)
from dronescan.ingest.quality import (
    QUALITY_FILE,
    Criterion,
    FlightMeasures,
    FlightQuality,
    TrafficLight,
    aggregate_scan_quality,
    assess_flight,
)
from dronescan.ingest.selection import select_keyframes
from dronescan.ingest.sharpness import texture_ratio
from dronescan.ingest.stage import ACCEPTED_WARNING, _long_edge_focal
from tests.test_ingest import (
    FPS,
    HEIGHT,
    SETTINGS_FPS,
    WIDTH,
    Frame,
    blur,
    ingest,
    make_scan,
    needs_ffmpeg,
    panning,
    require_ffmpeg,
    samples_of,
    texture,
    write_video,
)

__all__ = ["require_ffmpeg"]  # fixture re-exported from test_ingest

GOLDEN = Path(__file__).parent / "golden" / "quality_clips.yaml"
CLIP_SECONDS = 3

runner = CliRunner()


def golden() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))["clips"]
    return data


# ---------- synthetic clips ----------


def white_wall(count: int) -> list[Frame]:
    """Plain wall with slight sensor noise and a small moving mark (e.g. a light switch), so
    that there are keyframes and the ampel, not the keyframe count, decides."""
    rng = np.random.default_rng(5)
    frames = []
    for index in range(count):
        frame = np.clip(200 + rng.normal(0, 1.5, (HEIGHT, WIDTH)), 0, 255).astype(np.uint8)
        left = 10 + 6 * index
        frame[80:100, left : left + 12] = 120
        frames.append(frame)
    return frames


def clip_frames(name: str) -> list[Frame]:
    count = CLIP_SECONDS * FPS
    if name == "good":
        return panning(count)
    if name == "blurry":
        half = FPS // 2
        return [
            blur(frame, 12).astype(np.uint8) if (index // half) % 2 else frame
            for index, frame in enumerate(panning(count))
        ]
    if name == "dark":
        return [(frame // 10).astype(np.uint8) for frame in panning(count)]
    if name == "white_wall":
        return white_wall(count)
    if name == "fast_pan":
        return panning(count, step=30)
    raise ValueError(name)


@pytest.fixture(scope="module")
def clip_results(
    require_ffmpeg: None, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, tuple[int, dict[str, Any]]]:
    """Ingest every golden clip once: exit code and quality.json per clip."""
    results: dict[str, tuple[int, dict[str, Any]]] = {}
    for name in golden():
        tmp = tmp_path_factory.mktemp(name)
        scan_dir = make_scan(tmp, write_video(tmp / f"{name}.mp4", clip_frames(name)))
        result = ingest(scan_dir)
        quality = json.loads((scan_dir / "ingest" / "f01" / QUALITY_FILE).read_text())
        results[name] = (int(result.exit_code), quality)
    return results


# ---------- AC1: measures ----------


def test_texture_ratio_separates_structure_from_plain_walls() -> None:
    """Given a textured view, a plain noisy wall and a wall with a single straight edge,
    When the texture ratio is measured,
    Then only the textured view has corners in most cells (an edge alone is no feature).
    """
    cfg = load_settings().ingest
    plain = white_wall(1)[0]
    edge = np.full((HEIGHT, WIDTH), 60, dtype=np.uint8)
    edge[:, WIDTH // 2 :] = 200

    def ratio(frame: Frame) -> float:
        return texture_ratio(frame, cfg.texture_cell_px, cfg.texture_min_response)

    assert ratio(texture(WIDTH, HEIGHT)) > 0.8
    assert ratio(plain) < 0.05  # only the small mark
    assert ratio(edge) == 0.0


def test_phase_correlation_finds_a_known_shift() -> None:
    """Given two views of a textured wall, the second shifted by 12 px to the left,
    When correlated,
    Then the shift is found exactly with a clear peak; unrelated views give no clear peak.
    """
    wall = texture(WIDTH + 40, HEIGHT).astype(np.float32)
    first, second = wall[:, 20 : 20 + WIDTH], wall[:, 32 : 32 + WIDTH]

    shift = phase_correlation(first, second)
    unrelated = phase_correlation(first, texture(WIDTH, HEIGHT, seed=9).astype(np.float32))

    assert (shift.dx, shift.dy) == (-12.0, 0.0)
    assert shift.peak > 0.3
    assert unrelated.peak < load_settings().ingest.min_overlap_peak


def test_angular_speed_uses_the_long_edge_field_of_view() -> None:
    """Given a shift of 24 px on a 240 px wide thumbnail in 1/6 s and a 70° field of view,
    When converted, Then the view turned at 42 °/s, in portrait as in landscape.
    """
    landscape = Shift(dy=0, dx=24, peak=0.5, height=135, width=240)
    portrait = Shift(dy=24, dx=0, peak=0.5, height=240, width=135)

    assert angular_speed(landscape, 1 / 6, 70) == pytest.approx(42.0)
    assert angular_speed(portrait, 1 / 6, 70) == pytest.approx(42.0)


def test_field_of_view_from_a_focal_length() -> None:
    """Given a focal length of half the image edge, Then the edge spans 90°."""
    assert field_of_view_deg(1000, 500) == pytest.approx(90.0)


def test_camera_intrinsics_give_the_field_of_view() -> None:
    """Given a camera profile with intrinsics (landscape calibration),
    When the flight is portrait or landscape,
    Then the focal length along the long edge is used; without intrinsics there is none.
    """
    profile = CameraProfile.model_validate(
        {
            "name": "test",
            "description": "Test.",
            "model": "OPENCV",
            "intrinsics": Intrinsics(
                width=1920, height=1080, params=[1400, 1300, 960, 540, 0, 0, 0, 0]
            ),
            "source": "calibration",
        }
    )
    bare = profile.model_copy(update={"intrinsics": None})

    assert _long_edge_focal(profile, 1920, 1080) == pytest.approx(1400)
    assert _long_edge_focal(profile, 960, 540) == pytest.approx(700)
    assert _long_edge_focal(profile, 1080, 1920) is None  # another video mode
    assert _long_edge_focal(bare, 1920, 1080) is None
    assert _long_edge_focal(None, 1920, 1080) is None


def test_fast_and_lost_passages_are_merged_into_time_ranges() -> None:
    """Given frame pairs at 6 fps, two slow, then three too fast or without common view,
    one slow, and one fast again much later,
    When assessed, Then two passages are reported and the slow pairs are measured as well.
    """
    times = [i / 6 for i in range(8)] + [10.0, 10.0 + 1 / 6]
    slow = Shift(dy=0, dx=2, peak=0.5, height=135, width=240)
    fast = Shift(dy=0, dx=40, peak=0.5, height=135, width=240)
    lost = Shift(dy=0, dx=0, peak=0.01, height=135, width=240)
    shifts: list[Shift | None] = [None, slow, slow, fast, lost, fast, slow, slow, None, fast]

    stats = assess_turns(times, shifts, fov_deg=70, max_deg_s=30, min_peak=0.07, merge_gap_s=1.0)

    assert stats.measured == 8
    assert stats.fast == 4
    assert stats.ranges == [(times[2], times[5]), (10.0, 10.0 + 1 / 6)]


def test_passages_and_times_are_formatted_for_people() -> None:
    """Given passages in seconds, When formatted, Then they read as m:ss, at most `limit`."""
    assert format_time(75.9) == "1:15"
    assert merge_passages([(1, 2), (2.5, 3), (9, 10)], 1.0) == [(1, 3), (9, 10)]
    assert format_ranges([(12, 18), (65, 67)], 3) == "0:12–0:18, 1:05–1:07"
    assert format_ranges([(1, 2), (5, 6), (9, 10)], 2) == "0:01–0:02, 0:05–0:06 und 1 weitere"
    assert format_ranges([(12.1, 12.6)], 3) == "0:12"  # shorter than a second
    assert "30 °/s" in turn_hint(30) and "12 Sekunden" in turn_hint(30)


# ---------- AC1: ampel ----------


def measures(texture_values: list[float], shifts: list[Shift | None]) -> FlightMeasures:
    return FlightMeasures(
        times=[i / SETTINGS_FPS for i in range(len(texture_values))],
        texture=texture_values,
        shifts=shifts,
        fov_deg=70.0,
    )


def selection_of(count: int) -> Any:
    return select_keyframes(
        samples_of([20.0] * count, fps=SETTINGS_FPS),
        keyframes_per_s=SETTINGS_FPS,
        min_rel_sharpness=0.4,
        max_similarity=2.0,
    )


def test_weak_texture_turns_red_with_hint_and_passage() -> None:
    """Given a flight where half the frames show a plain wall,
    When assessed,
    Then the texture criterion is red with the structure hint, the passage is named, and
    the turning of the plain frames is not judged (no structure, nothing to measure).
    """
    cfg = load_settings().ingest
    values = [0.8] * 6 + [0.05] * 6
    lost = Shift(dy=0, dx=0, peak=0.01, height=135, width=240)
    still = Shift(dy=0, dx=0, peak=0.9, height=135, width=240)
    shifts: list[Shift | None] = [None] + [still] * 5 + [lost] * 6

    quality = assess_flight("f01", selection_of(12), [128.0] * 12, cfg, measures(values, shifts))

    assert quality.texture is not None and quality.turning is not None
    assert quality.texture.light is TrafficLight.RED
    assert quality.texture.value == pytest.approx(0.5)
    assert HINT_LOW_TEXTURE in quality.hints
    assert quality.texture_passages == [(1.0, 2.0)]
    assert quality.turning.light is TrafficLight.GREEN
    assert quality.overall is TrafficLight.RED


def test_fast_turning_turns_red_with_hint() -> None:
    """Given a textured flight turned at 84 °/s half of the time,
    When assessed, Then the turning criterion is red with the 30 °/s hint and the p90 speed.
    """
    cfg = load_settings().ingest
    slow = Shift(dy=0, dx=2, peak=0.5, height=135, width=240)
    fast = Shift(dy=0, dx=48, peak=0.5, height=135, width=240)
    shifts: list[Shift | None] = [None] + [slow, fast] * 5 + [slow]

    quality = assess_flight(
        "f01", selection_of(12), [128.0] * 12, cfg, measures([0.8] * 12, shifts)
    )

    assert quality.turning is not None
    assert quality.turning.light is TrafficLight.RED
    assert turn_hint(cfg.max_turn_deg_s) in quality.hints
    assert quality.turn_p90_deg_s == pytest.approx(84.0)
    assert quality.fov_deg == 70.0


def test_several_flights_with_risky_criteria_get_the_doorway_hint() -> None:
    """Given two flights, one with weak texture,
    When the scan is aggregated,
    Then the hint to fly doorways twice is added (the flights must share an area); one
    flight alone does not get it.
    """
    green = Criterion(light=TrafficLight.GREEN, value=0.0)
    weak = Criterion(light=TrafficLight.YELLOW, value=0.2, hints=[HINT_LOW_TEXTURE])
    base = {"sharpness": green, "exposure": green, "motion": green, "coverage": green}
    good = FlightQuality.model_validate(
        {"flight_id": "f01", "overall": TrafficLight.GREEN, "texture": green, **base}
    )
    bad = FlightQuality.model_validate(
        {"flight_id": "f02", "overall": TrafficLight.YELLOW, "texture": weak, **base}
    )

    assert HINT_DOORWAYS_TWICE in aggregate_scan_quality([good, bad]).hints
    assert HINT_DOORWAYS_TWICE not in aggregate_scan_quality([bad]).hints
    assert HINT_DOORWAYS_TWICE not in aggregate_scan_quality([good, good]).hints


# ---------- AC5: golden synthetic clips ----------


@needs_ffmpeg
@pytest.mark.parametrize("name", sorted(golden()))
def test_synthetic_clip_matches_the_golden_ampel(
    clip_results: dict[str, tuple[int, dict[str, Any]]], name: str
) -> None:
    """Given a synthetic clip with one typical problem (blur, dark, plain wall, fast pan),
    When ingested,
    Then the criterion for that problem has the golden light, and the exit code matches.
    """
    expected = golden()[name]
    exit_code, quality = clip_results[name]

    assert exit_code == expected["exit_code"]
    if "overall" in expected:
        assert quality["overall"] == expected["overall"]
    for criterion, light in expected.get("lights", {}).items():
        assert quality[criterion]["light"] == light, criterion
    if "min_texture_value" in expected:
        assert quality["texture"]["value"] >= expected["min_texture_value"]
    if "min_turn_p90_deg_s" in expected:
        assert quality["turn_p90_deg_s"] >= expected["min_turn_p90_deg_s"]


@needs_ffmpeg
def test_fast_pan_warning_names_the_passage(tmp_path: Path) -> None:
    """Given a clip that pans slowly, then too fast for one second, then slowly again,
    When ingested,
    Then it is processed (yellow at most), and the warning names the fast passage in video
    time, not image content.
    """
    slow, fast = panning(2 * FPS), panning(FPS, step=40)
    frames = slow + fast + panning(5 * FPS)
    scan_dir = make_scan(tmp_path, write_video(tmp_path / "pan.mp4", frames))

    result = ingest(scan_dir)

    assert result.exit_code is ExitCode.OK
    warning = next(w for w in result.manifest.warnings if "Drehung" in w)
    assert "zu schnell gedreht bei 0:0" in warning


# ---------- AC4: process anyway ----------


@needs_ffmpeg
def test_accepted_red_quality_is_processed_and_recorded(tmp_path: Path) -> None:
    """Given a red recording (plain wall),
    When ingested with accept_quality,
    Then it succeeds with a warning and the hints, and the manifest records the acceptance;
    a later run without the flag reuses that result (cache) instead of failing again.
    """
    scan_dir = make_scan(tmp_path, write_video(tmp_path / "wall.mp4", white_wall(3 * FPS)))

    result = ingest(scan_dir, accept_quality=True)
    again = ingest(scan_dir)

    assert result.exit_code is ExitCode.OK
    assert ACCEPTED_WARNING in result.manifest.warnings
    assert HINT_LOW_TEXTURE in result.manifest.hints
    assert result.manifest.metrics["quality"]["overall"] == "rot"
    assert result.manifest.metrics["quality"]["accepted"] is True
    assert again.exit_code is ExitCode.OK and again.skipped


@needs_ffmpeg
def test_cli_accept_quality_flag(tmp_path: Path) -> None:
    """Given a red recording,
    When `drone-scan ingest` runs without and then with --accept-quality,
    Then the first run exits 20 with the error code, the second exits 0 with a warning.
    """
    scan_dir = make_scan(tmp_path, write_video(tmp_path / "wall.mp4", white_wall(3 * FPS)))

    refused = runner.invoke(app, ["ingest", "--scan", str(scan_dir)])
    accepted = runner.invoke(app, ["ingest", "--scan", str(scan_dir), "--accept-quality"])

    assert refused.exit_code == 20
    assert "ingest.quality_red" in refused.output
    assert accepted.exit_code == 0
    assert "trotzdem" in accepted.output


def test_only_ingest_offers_accept_quality() -> None:
    """Given the stage commands, Then only ingest has --accept-quality (sfm cannot skip it)."""
    assert "--accept-quality" in runner.invoke(app, ["ingest", "--help"]).output
    assert "--accept-quality" not in runner.invoke(app, ["sfm", "--help"]).output
