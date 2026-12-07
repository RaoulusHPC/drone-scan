# SPDX-License-Identifier: AGPL-3.0-or-later
"""Central configuration with YAML profiles and env overrides (KAN-20, AC 1 and AC 3)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from dronescan.common.config import (
    DEFAULT_PROFILE,
    ProfileError,
    Settings,
    available_profiles,
    is_preview_profile,
    load_settings,
)


def write_profile(directory: Path, name: str, body: str) -> Path:
    path = directory / f"{name}.yaml"
    path.write_text(body, encoding="utf-8")
    return path


VALID_PROFILE = """\
vram_limit_gb: 3.0
gpu_device: 0
gpu:
  allow_fp16: false
  lock_timeout_s: 1800
  lock_poll_s: 1
ingest:
  analysis_fps: 6
  analysis_edge_px: 480
  keyframes_per_s: 2
  min_rel_sharpness: 0.4
  similarity_edge_px: 64
  max_similarity: 0.99
  max_image_edge_px: 800
  jpeg_qscale: 2
  min_keyframes: 3
  min_decoded_ratio: 0.9
  blurry_warn_ratio: 0.2
  blurry_bad_ratio: 0.5
  duplicate_warn_ratio: 0.3
  duplicate_bad_ratio: 0.6
  min_coverage_ratio: 0.5
  target_coverage_ratio: 0.75
  exposure_dark_bad: 25
  exposure_dark_warn: 70
  exposure_bright_warn: 190
  exposure_bright_bad: 230
  texture_cell_px: 24
  texture_min_response: 25
  texture_min_ratio: 0.25
  texture_warn_ratio: 0.1
  texture_bad_ratio: 0.3
  motion_edge_px: 240
  default_fov_deg: 70
  max_turn_deg_s: 30
  min_overlap_peak: 0.07
  fast_turn_warn_ratio: 0.1
  fast_turn_bad_ratio: 0.3
  passage_merge_gap_s: 1.0
  max_listed_passages: 3
sfm:
  max_image_edge_px: 800
  max_num_features: 2000
  max_num_matches: 2000
  camera_model: SIMPLE_RADIAL
  exhaustive_max_keyframes: 100
  sequential_overlap: 5
  loop_vocab_words: 256
  loop_vocab_iterations: 5
  loop_vocab_rounds: 1
  loop_vocab_max_descriptors: 100000
  loop_vocab_timeout_s: 60
  min_registration_ratio: 0.8
  target_registration_ratio: 0.9
  oom_retry_image_edge_px: 400
  oom_retry_num_features: 1000
  oom_retry_num_matches: 1000
  min_link_matches: 15
  min_link_pairs: 1
  low_features_per_image: 500
  min_gap_keyframes: 3
  max_listed_passages: 3
  merge_edge_keyframes: 20
  merge_stride: 5
  merge_max_pairs: 20000
calibration:
  sample_fps: 1
  max_image_edge_px: 640
  min_corners_per_view: 6
  min_views: 3
  max_views: 5
  max_rms_error_px: 2.0
splat:
  strategy: mcmc
  max_iterations: 1000
  max_gaussians: 10000
  max_image_edge_px: 400
  sh_degree: 1
  holdout_every: 4
  overfit_warn_gap_db: 4.0
  oom_retry_max_gaussians: 5000
  oom_retry_image_edge_px: 320
  timeout_s: 600
  eval_at: []
compress:
  max_gaussians: 10000
  min_opacity: 0.01
  sh_degree: 0
search:
  detector_batch_size: 1
server:
  host: 127.0.0.1
  port: 8765
  events_poll_s: 0.5
  queue_poll_s: 1
  cancel_grace_s: 5
  shutdown_grace_s: 1
  max_upload_gb: 1
  upload_stale_h: 1
  upload_idle_timeout_s: 30
  lan_ca_days: 30
  lan_cert_days: 30
  lan_cert_renew_days: 1
  lan_pair_ttl_min: 1
  lan_session_days: 1
  lan_pair_failures_per_min: 5
"""


def test_shipped_profiles_are_available() -> None:
    """Given the packaged profiles,
    When they are listed,
    Then low_vram_6gb (default) and default_8gb exist.
    """
    assert {"low_vram_6gb", "default_8gb"} <= set(available_profiles())
    assert DEFAULT_PROFILE == "low_vram_6gb"


def test_default_profile_respects_6gb_budget() -> None:
    """Given no profile argument and no environment,
    When the settings are loaded,
    Then the low_vram_6gb profile is used and leaves headroom for the CUDA context
    below the 5.5 GB peak budget (Q-2).
    """
    settings = load_settings()

    assert settings.profile == "low_vram_6gb"
    assert settings.vram_limit_gb <= 5.0


def test_default_8gb_profile_has_larger_limits() -> None:
    """Given the default_8gb profile,
    When it is loaded,
    Then its limits are at least those of low_vram_6gb.
    """
    low = load_settings("low_vram_6gb")
    high = load_settings("default_8gb")

    assert high.profile == "default_8gb"
    assert high.vram_limit_gb > low.vram_limit_gb
    assert high.vram_limit_gb <= 7.0  # display + CUDA context on an 8 GB card
    assert high.splat.max_gaussians >= low.splat.max_gaussians
    assert high.sfm.max_image_edge_px >= low.sfm.max_image_edge_px


def test_profile_selected_via_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given DRONESCAN_PROFILE=default_8gb,
    When the settings are loaded without argument,
    Then the default_8gb profile is used.
    """
    monkeypatch.setenv("DRONESCAN_PROFILE", "default_8gb")

    assert load_settings().profile == "default_8gb"


def test_profile_argument_wins_over_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given DRONESCAN_PROFILE=default_8gb and an explicit profile argument,
    When the settings are loaded,
    Then the argument wins (CLI --profile beats the environment).
    """
    monkeypatch.setenv("DRONESCAN_PROFILE", "default_8gb")

    settings = load_settings("low_vram_6gb")

    assert settings.profile == "low_vram_6gb"
    assert settings.vram_limit_gb < load_settings("default_8gb").vram_limit_gb


def test_vram_limit_overridden_by_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given DRONESCAN_VRAM_LIMIT_GB=4.25,
    When any profile is loaded,
    Then the environment value replaces the profile value.
    """
    monkeypatch.setenv("DRONESCAN_VRAM_LIMIT_GB", "4.25")

    assert load_settings("default_8gb").vram_limit_gb == pytest.approx(4.25)


def test_nested_value_overridden_by_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given DRONESCAN_SPLAT__MAX_GAUSSIANS=1234567,
    When the profile is loaded,
    Then only that nested value changes and the rest of the section is kept.
    """
    baseline = load_settings()
    monkeypatch.setenv("DRONESCAN_SPLAT__MAX_GAUSSIANS", "1234567")

    settings = load_settings()

    assert settings.splat.max_gaussians == 1_234_567
    assert settings.splat.max_iterations == baseline.splat.max_iterations


@pytest.mark.parametrize("value", ["-1", "0", "abc"])
def test_invalid_vram_limit_is_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Given an invalid DRONESCAN_VRAM_LIMIT_GB (negative, zero, not a number),
    When the settings are loaded,
    Then a validation error names the field.
    """
    monkeypatch.setenv("DRONESCAN_VRAM_LIMIT_GB", value)

    with pytest.raises(ValidationError, match="vram_limit_gb"):
        load_settings()


def test_unknown_profile_explains_remedy() -> None:
    """Given a profile name that does not exist,
    When the settings are loaded,
    Then a ProfileError names the available profiles as remedy.
    """
    with pytest.raises(ProfileError) as excinfo:
        load_settings("huge_24gb")

    message = str(excinfo.value)
    assert "huge_24gb" in message
    assert "low_vram_6gb" in message


@pytest.mark.parametrize("name", ["../etc/passwd", "Low-VRAM", ""])
def test_invalid_profile_name_is_rejected(name: str) -> None:
    """Given a profile name with path separators or invalid characters,
    When the settings are loaded,
    Then a ProfileError is raised before any file is read.
    """
    with pytest.raises(ProfileError):
        load_settings(name)


def test_unknown_key_in_profile_is_rejected(tmp_path: Path) -> None:
    """Given a profile file with a misspelled key,
    When it is loaded,
    Then validation fails instead of silently ignoring the typo.
    """
    write_profile(tmp_path, "typo", VALID_PROFILE + "vram_limt_gb: 2.0\n")

    with pytest.raises(ValidationError, match="vram_limt_gb"):
        load_settings("typo", profiles_dir=tmp_path)


def test_yaml_syntax_error_is_explained(tmp_path: Path) -> None:
    """Given a profile file with broken YAML syntax,
    When it is loaded,
    Then a ProfileError names the profile and the remedy instead of a traceback.
    """
    write_profile(tmp_path, "syntax", "vram_limit_gb: [5.0\n")

    with pytest.raises(ProfileError, match=r"(?s)syntax.*Abhilfe"):
        load_settings("syntax", profiles_dir=tmp_path)


def test_profile_must_be_a_mapping(tmp_path: Path) -> None:
    """Given a profile file that is not a YAML mapping,
    When it is loaded,
    Then a ProfileError explains the expected format.
    """
    write_profile(tmp_path, "broken", "- just\n- a list\n")

    with pytest.raises(ProfileError, match="broken"):
        load_settings("broken", profiles_dir=tmp_path)


def test_custom_profile_directory(tmp_path: Path) -> None:
    """Given a valid profile in a custom directory,
    When it is loaded,
    Then all sections come from that file.
    """
    write_profile(tmp_path, "tiny", VALID_PROFILE)

    settings = load_settings("tiny", profiles_dir=tmp_path)

    assert isinstance(settings, Settings)
    assert settings.profile == "tiny"
    assert settings.vram_limit_gb == pytest.approx(3.0)
    assert settings.search.detector_batch_size == 1


def test_keyframe_rate_above_analysis_rate_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given more keyframes per second than analysed frames,
    When the settings are loaded,
    Then validation fails instead of silently delivering fewer keyframes.
    """
    monkeypatch.setenv("DRONESCAN_INGEST__KEYFRAMES_PER_S", "30")

    with pytest.raises(ValidationError, match="analysis_fps"):
        load_settings()


@pytest.mark.parametrize(
    ("var", "value", "match"),
    [
        ("DRONESCAN_INGEST__BLURRY_WARN_RATIO", "0.9", "blurry_warn_ratio"),
        ("DRONESCAN_INGEST__DUPLICATE_WARN_RATIO", "0.9", "duplicate_warn_ratio"),
        ("DRONESCAN_INGEST__MIN_COVERAGE_RATIO", "0.9", "min_coverage_ratio"),
        ("DRONESCAN_INGEST__EXPOSURE_BRIGHT_WARN", "20", "exposure thresholds"),
        ("DRONESCAN_INGEST__TEXTURE_WARN_RATIO", "0.9", "texture_warn_ratio"),
        ("DRONESCAN_INGEST__FAST_TURN_WARN_RATIO", "0.9", "fast_turn_warn_ratio"),
    ],
)
def test_inconsistent_quality_thresholds_are_rejected(
    monkeypatch: pytest.MonkeyPatch, var: str, value: str, match: str
) -> None:
    """Given a quality-ampel threshold (KAN-34) set above its own 'bad' counterpart,
    When the settings are loaded,
    Then validation fails instead of silently giving a wrong (or inverted) ampel.
    """
    monkeypatch.setenv(var, value)

    with pytest.raises(ValidationError, match=match):
        load_settings()


def test_calibration_views_must_be_consistent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given more required than usable calibration views (KAN-29),
    When the settings load,
    Then they are rejected.
    """
    monkeypatch.setenv("DRONESCAN_CALIBRATION__MIN_VIEWS", "50")

    with pytest.raises(ValidationError, match="min_views must not exceed max_views"):
        load_settings()


def test_calibration_needs_at_least_two_views(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DRONESCAN_CALIBRATION__MIN_VIEWS", "1")
    monkeypatch.setenv("DRONESCAN_CALIBRATION__MAX_VIEWS", "1")

    with pytest.raises(ValidationError, match="max_views"):
        load_settings()


def test_splat_values_follow_spike_01() -> None:
    """Given the low_vram_6gb profile,
    When the splat section is read,
    Then it uses MCMC with 1.5 M Gaussians at 1200 px (spike-01 §7) and a smaller retry.
    """
    splat = load_settings("low_vram_6gb").splat
    assert (splat.strategy, splat.max_gaussians, splat.max_image_edge_px) == (
        "mcmc",
        1_500_000,
        1200,
    )
    assert splat.oom_retry_max_gaussians < splat.max_gaussians
    assert splat.oom_retry_image_edge_px < splat.max_image_edge_px


def test_splat_retry_must_be_smaller(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given an OOM retry cap that is not smaller than the normal cap,
    When the settings are loaded,
    Then validation fails (the retry would hit the same out-of-memory error).
    """
    monkeypatch.setenv("DRONESCAN_SPLAT__OOM_RETRY_MAX_GAUSSIANS", "1500000")

    with pytest.raises(ValidationError, match="oom_retry"):
        load_settings("low_vram_6gb")


# --- profile inheritance and the preview profile (KAN-100, ADR-0015) ----------------------
def test_preview_profile_differs_from_low_vram_only_in_iterations() -> None:
    """Given the shipped preview profile,
    When it is loaded next to low_vram_6gb,
    Then it is marked as preview, trains fewer iterations and keeps every other value
    (besides its remaining-time model of recon), so its VRAM budget is the one of
    low_vram_6gb (ADR-0015).
    """
    preview = load_settings("preview_6gb")
    full = load_settings("low_vram_6gb")

    assert preview.preview is True
    assert full.preview is False
    assert preview.splat.max_iterations < full.splat.max_iterations
    assert preview.vram_limit_gb == full.vram_limit_gb
    ignore: dict[str, Any] = {
        "profile": True,
        "preview": True,
        "splat": {"max_iterations"},
        "server": {"eta": {"recon": {"per_iteration_s", "curve"}}},
    }
    assert preview.model_dump(exclude=ignore) == full.model_dump(exclude=ignore)


@pytest.mark.parametrize("name", ["low_vram_6gb", "default_8gb"])
def test_preview_of_a_full_profile_reuses_ingest_and_sfm(name: str) -> None:
    """Given a shipped full profile and the preview profile it names,
    When the cache keys of ingest and sfm are built with both,
    Then they are equal: a full run after a preview takes ingest and sfm from the cache, and
    the preview has the VRAM limit of its full profile; only recon trains fewer iterations.
    """
    from dronescan.ingest.stage import IngestStage
    from dronescan.sfm.stage import SfmStage

    full = load_settings(name)
    preview_name = full.server.preview_profile
    assert preview_name is not None and preview_name in available_profiles()
    preview = load_settings(preview_name)

    assert (full.preview, preview.preview) == (False, True)
    assert preview.server.preview_profile == preview_name
    for stage in (IngestStage(), SfmStage()):
        assert stage.params(preview) == stage.params(full)
    assert preview.vram_limit_gb == full.vram_limit_gb
    assert preview.splat.max_iterations < full.splat.max_iterations


def test_preview_flag_is_not_taken_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given DRONESCAN_PREVIEW=true,
    When a full profile is loaded,
    Then it stays a full profile: only the profile decides what is a preview.
    """
    monkeypatch.setenv("DRONESCAN_PREVIEW", "true")

    assert load_settings("low_vram_6gb").preview is False
    assert is_preview_profile("low_vram_6gb") is False
    assert is_preview_profile("preview_6gb") is True
    assert is_preview_profile("gibt_es_nicht") is False


def test_extends_with_an_empty_section_is_explained(tmp_path: Path) -> None:
    """Given an extending profile with an empty section ('splat:' and nothing below),
    When it is loaded,
    Then a ProfileError names the section instead of dropping the inherited values.
    """
    write_profile(tmp_path, "base", VALID_PROFILE)
    write_profile(tmp_path, "child", "extends: base\nsplat:\n")

    with pytest.raises(ProfileError, match=r"(?s)splat.*Abhilfe"):
        load_settings("child", profiles_dir=tmp_path)


def test_extends_merges_nested_sections(tmp_path: Path) -> None:
    """Given a profile that extends another one and overrides a single nested value,
    When it is loaded,
    Then the value is overridden and its sibling values come from the base profile.
    """
    write_profile(tmp_path, "base", VALID_PROFILE)
    write_profile(tmp_path, "child", "extends: base\nsplat:\n  max_iterations: 500\n")

    settings = load_settings("child", profiles_dir=tmp_path)

    assert settings.profile == "child"
    assert settings.splat.max_iterations == 500
    assert settings.splat.max_gaussians == 10000
    assert settings.vram_limit_gb == pytest.approx(3.0)


def test_extends_with_environment_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given an extending profile and an environment override,
    When it is loaded,
    Then the environment still wins over both profile files.
    """
    write_profile(tmp_path, "base", VALID_PROFILE)
    write_profile(tmp_path, "child", "extends: base\nsplat:\n  max_iterations: 500\n")
    monkeypatch.setenv("DRONESCAN_SPLAT__MAX_ITERATIONS", "700")

    assert load_settings("child", profiles_dir=tmp_path).splat.max_iterations == 700


def test_extends_unknown_base_is_explained(tmp_path: Path) -> None:
    """Given a profile that extends a missing profile,
    When it is loaded,
    Then a ProfileError names the missing base and a remedy.
    """
    write_profile(tmp_path, "child", "extends: nowhere\n")

    with pytest.raises(ProfileError, match=r"(?s)nowhere.*Abhilfe"):
        load_settings("child", profiles_dir=tmp_path)


def test_extends_cycle_is_rejected(tmp_path: Path) -> None:
    """Given two profiles that extend each other,
    When one is loaded,
    Then a ProfileError reports the cycle instead of recursing forever.
    """
    write_profile(tmp_path, "a", "extends: b\n")
    write_profile(tmp_path, "b", "extends: a\n")

    with pytest.raises(ProfileError, match="Zyklus"):
        load_settings("a", profiles_dir=tmp_path)
