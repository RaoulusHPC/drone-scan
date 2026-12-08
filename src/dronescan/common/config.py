# SPDX-License-Identifier: AGPL-3.0-or-later
"""Central configuration: YAML profiles plus environment overrides.

Priority (highest first):
1. environment variables ``DRONESCAN_*`` (nested sections via ``__``,
   e.g. ``DRONESCAN_SPLAT__MAX_GAUSSIANS``),
2. the selected YAML profile (``--profile`` argument > ``DRONESCAN_PROFILE`` >
   ``low_vram_6gb``); ``extends: <profile>`` takes every value of that profile and
   overrides only what the file sets (nested sections merge, KAN-100),
3. nothing else: every value must come from a profile, so stages contain no
   magic numbers (CLAUDE.md).

VRAM values are GiB (1024**3 bytes).
"""

from __future__ import annotations

import os
import re
from importlib import resources
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
    ValidationError,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from dronescan.common.camera_models import CameraModel
from dronescan.recon.job import SceneVariant  # pydantic-only contract module, no cycle

DEFAULT_PROFILE = "low_vram_6gb"
ENV_PREFIX = "DRONESCAN_"
PROFILE_ENV_VAR = f"{ENV_PREFIX}PROFILE"
MAX_VRAM_LIMIT_GB = 80.0  # sanity bound (largest data-centre GPUs), catches unit mistakes
_PROFILE_NAME = re.compile(r"^[a-z0-9_]+$")


class ProfileError(ValueError):
    """A configuration profile is missing or malformed."""


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GpuSettings(_Section):
    allow_fp16: bool = Field(
        description="fp16/AMP allowed; only used on sm_70+ (Pascal stays fp32, ADR-0010)."
    )
    lock_file: Path | None = Field(
        default=None,
        description="GPU lock file for all cards (KAN-80; tests). Default: one gpu-<uuid>.lock per "
        "card (KAN-92), gpu.lock without nvidia-smi, in $DRONESCAN_GPU_LOCK_DIR, else "
        "$XDG_STATE_HOME/drone-scan, else ~/.local/state/drone-scan.",
    )
    lock_timeout_s: float = Field(
        ge=0,
        description="Seconds a GPU stage waits for another GPU job before it gives up (0 = fail "
        "immediately).",
    )
    lock_poll_s: float = Field(gt=0, description="Seconds between attempts to take the GPU lock.")


class IngestSettings(_Section):
    analysis_fps: float = Field(
        gt=0, le=60, description="Frames per second checked for sharpness and similarity."
    )
    analysis_edge_px: int = Field(ge=64, description="Longest edge of the analysis frames.")
    keyframes_per_s: float = Field(gt=0, description="Target rate: one keyframe per time window.")
    min_rel_sharpness: float = Field(
        ge=0, le=1, description="Sharpness threshold as a fraction of the median of the video."
    )
    similarity_edge_px: int = Field(
        ge=8, description="Longest edge of the thumbnails compared by the duplicate filter."
    )
    max_similarity: float = Field(
        gt=0,
        description="Correlation with the previous keyframe from which a frame is a duplicate "
        "(above 1 disables the filter).",
    )
    max_image_edge_px: PositiveInt = Field(description="Longest edge of the extracted JPEGs.")
    jpeg_qscale: int = Field(ge=1, le=31, description="ffmpeg JPEG quality (2 = very high).")
    min_keyframes: PositiveInt = Field(
        description="Fewer keyframes in the whole scan cannot be reconstructed (exit 20)."
    )
    min_decoded_ratio: float = Field(
        ge=0, le=1, description="Warn if less of the video duration could be decoded."
    )
    blurry_warn_ratio: float = Field(
        ge=0, le=1, description="Share of windows lost to blur (Q-9) above which: yellow."
    )
    blurry_bad_ratio: float = Field(
        ge=0, le=1, description="Share of windows lost to blur above which: red."
    )
    duplicate_warn_ratio: float = Field(
        ge=0,
        le=1,
        description="Share of windows that were a duplicate of the last keyframe (camera stood "
        "still) above which: yellow.",
    )
    duplicate_bad_ratio: float = Field(
        ge=0, le=1, description="Share of duplicate windows above which: red."
    )
    min_coverage_ratio: float = Field(
        ge=0, le=1, description="Share of windows with a new keyframe below which: red (Q-9)."
    )
    target_coverage_ratio: float = Field(
        ge=0, le=1, description="Share of windows with a new keyframe below which: yellow."
    )
    exposure_dark_bad: float = Field(
        ge=0, le=255, description="Median grey level (0..255) below which: red (too dark)."
    )
    exposure_dark_warn: float = Field(
        ge=0, le=255, description="Median grey level below which: yellow (too dark)."
    )
    exposure_bright_warn: float = Field(
        ge=0, le=255, description="Median grey level above which: yellow (too bright)."
    )
    exposure_bright_bad: float = Field(
        ge=0, le=255, description="Median grey level above which: red (too bright)."
    )
    # Texture and turning (KAN-99): the share of the video with too little structure for
    # features, or turned too fast to overlap, predicts a failing SfM before it runs.
    texture_cell_px: int = Field(
        ge=4, description="Edge of the grid cells (analysis pixels) checked for a corner."
    )
    texture_min_response: float = Field(
        gt=0,
        description="Corner strength (smaller structure-tensor eigenvalue, grey levels²) from "
        "which a cell counts as textured.",
    )
    texture_min_ratio: float = Field(
        ge=0, le=1, description="Share of textured cells below which a frame counts as weak."
    )
    texture_warn_ratio: float = Field(
        ge=0, le=1, description="Share of weak frames above which: yellow."
    )
    texture_bad_ratio: float = Field(ge=0, le=1, description="Share of weak frames: red.")
    motion_edge_px: int = Field(
        ge=32, description="Longest edge of the thumbnails compared for the turning speed."
    )
    default_fov_deg: float = Field(
        gt=0,
        lt=180,
        description="Field of view along the long image edge of flights without camera "
        "intrinsics (smartphone main camera, about 26 mm equivalent).",
    )
    max_turn_deg_s: float = Field(
        gt=0, description="Turning speed (°/s) above which a passage counts as too fast."
    )
    min_overlap_peak: float = Field(
        gt=0,
        le=1,
        description="Phase-correlation peak below which two consecutive frames share no view "
        "(counts as too fast).",
    )
    fast_turn_warn_ratio: float = Field(
        ge=0, le=1, description="Share of frame pairs turned too fast above which: yellow."
    )
    fast_turn_bad_ratio: float = Field(
        ge=0, le=1, description="Share of frame pairs turned too fast above which: red."
    )
    passage_merge_gap_s: float = Field(
        ge=0, description="Problem passages closer than this are reported as one."
    )
    max_listed_passages: PositiveInt = Field(
        description="Passages named per flight in a warning; further ones are only counted."
    )

    @model_validator(mode="after")
    def _enough_analysis_frames(self) -> Self:
        if self.keyframes_per_s > self.analysis_fps:
            raise ValueError("keyframes_per_s must not exceed analysis_fps")
        return self

    @model_validator(mode="after")
    def _consistent_quality_thresholds(self) -> Self:
        if self.blurry_warn_ratio > self.blurry_bad_ratio:
            raise ValueError("blurry_warn_ratio must not exceed blurry_bad_ratio")
        if self.duplicate_warn_ratio > self.duplicate_bad_ratio:
            raise ValueError("duplicate_warn_ratio must not exceed duplicate_bad_ratio")
        if self.min_coverage_ratio > self.target_coverage_ratio:
            raise ValueError("min_coverage_ratio must not exceed target_coverage_ratio")
        if not (
            self.exposure_dark_bad
            <= self.exposure_dark_warn
            < self.exposure_bright_warn
            <= self.exposure_bright_bad
        ):
            raise ValueError(
                "exposure thresholds must satisfy dark_bad <= dark_warn < bright_warn <= bright_bad"
            )
        if self.texture_warn_ratio > self.texture_bad_ratio:
            raise ValueError("texture_warn_ratio must not exceed texture_bad_ratio")
        if self.fast_turn_warn_ratio > self.fast_turn_bad_ratio:
            raise ValueError("fast_turn_warn_ratio must not exceed fast_turn_bad_ratio")
        return self


class SfmSettings(_Section):
    max_image_edge_px: PositiveInt = Field(description="Longest image edge for feature extraction.")
    max_num_features: PositiveInt = Field(description="SIFT features per image.")
    max_num_matches: PositiveInt = Field(
        description="Features per image the GPU matcher can hold (determines its VRAM)."
    )
    camera_model: CameraModel = Field(
        description="COLMAP camera model of flights without a camera profile (KAN-29); COLMAP "
        "estimates the intrinsics, one camera per flight."
    )
    exhaustive_max_keyframes: PositiveInt = Field(
        description="Up to this many keyframes all pairs are matched, above it sequential "
        "matching with loop detection (PO decision 2026-11-25)."
    )
    sequential_overlap: PositiveInt = Field(description="Neighbours matched per keyframe.")
    loop_vocab_words: PositiveInt = Field(
        description="Words of the vocabulary tree built from the scan's own features."
    )
    loop_vocab_iterations: PositiveInt = Field(description="k-means iterations of the tree.")
    loop_vocab_rounds: PositiveInt = Field(description="k-means restarts of the tree.")
    loop_vocab_max_descriptors: PositiveInt = Field(
        description="Descriptors sampled for building the tree (CPU time, RAM)."
    )
    loop_vocab_timeout_s: PositiveInt = Field(
        description="Give up building the tree after this time and match without loop detection."
    )
    min_registration_ratio: float = Field(
        gt=0, le=1, description="Share of keyframes in the largest model; below it exit 20."
    )
    target_registration_ratio: float = Field(
        gt=0, le=1, description="Target Q-3; below it the stage warns."
    )
    oom_retry_image_edge_px: PositiveInt = Field(
        description="Longest image edge for the second attempt after running out of VRAM."
    )
    oom_retry_num_features: PositiveInt = Field(
        description="SIFT features per image for the second attempt."
    )
    oom_retry_num_matches: PositiveInt = Field(
        description="Match capacity for the second attempt (SIFT may exceed the feature limit)."
    )
    # Diagnosis of failing reconstructions (KAN-99), read from COLMAP's database.
    min_link_matches: PositiveInt = Field(
        description="Verified matches from which an image pair counts as overlapping (COLMAP's "
        "Mapper.min_num_matches)."
    )
    min_link_pairs: PositiveInt = Field(
        description="Overlapping image pairs from which two flights count as connected."
    )
    low_features_per_image: PositiveInt = Field(
        description="Median features per image below which a failure is blamed on texture."
    )
    min_gap_keyframes: PositiveInt = Field(
        description="Consecutive keyframes missing in the model from which a passage is named."
    )
    max_listed_passages: PositiveInt = Field(
        description="Passages named per flight in a hint; further ones are only counted."
    )
    # Several flights in one model (KAN-38): pairs between flights in addition to sequential
    # matching (exhaustive matching compares them anyway).
    merge_edge_keyframes: PositiveInt = Field(
        description="First and last keyframes of a flight (doorways) matched against the others."
    )
    merge_stride: PositiveInt = Field(
        description="Every n-th keyframe of the other flights is matched against the edges."
    )
    merge_max_pairs: NonNegativeInt = Field(
        description="Budget of pairs between flights (matching time); 0 switches it off."
    )

    @model_validator(mode="after")
    def _consistent_limits(self) -> Self:
        if self.min_registration_ratio > self.target_registration_ratio:
            raise ValueError("min_registration_ratio must not exceed target_registration_ratio")
        if self.max_num_matches < self.max_num_features:
            raise ValueError("max_num_matches must not be smaller than max_num_features")
        if (
            self.oom_retry_image_edge_px >= self.max_image_edge_px
            or self.oom_retry_num_features >= self.max_num_features
            or self.oom_retry_num_matches >= self.max_num_matches
        ):
            raise ValueError("oom_retry_* values must be smaller than the normal ones")
        if self.oom_retry_num_matches < self.oom_retry_num_features:
            raise ValueError(
                "oom_retry_num_matches must not be smaller than oom_retry_num_features"
            )
        return self


class CalibrationSettings(_Section):
    """`drone-scan camera calibrate` (KAN-29): pattern video -> camera profile."""

    sample_fps: float = Field(
        gt=0, le=60, description="Frames per second searched for the pattern."
    )
    max_image_edge_px: PositiveInt = Field(
        description="Longest edge of the analysed frames; the profile refers to this size."
    )
    min_corners_per_view: int = Field(
        ge=4, description="Pattern corners a frame needs to count as a view."
    )
    min_views: PositiveInt = Field(
        description="Fewer views than this cannot be calibrated (exit 20)."
    )
    max_views: int = Field(
        ge=2, description="Views used at most, evenly spread over the video (computing time)."
    )
    max_rms_error_px: float = Field(
        gt=0, description="Reprojection error above which the calibration is rejected (exit 20)."
    )

    @model_validator(mode="after")
    def _view_range(self) -> Self:
        if self.min_views > self.max_views:
            raise ValueError("min_views must not exceed max_views")
        return self


class SplatSettings(_Section):
    """Stage ``recon`` (Gaussian splatting with gsplat, KAN-41); values from spike-01 §7."""

    strategy: Literal["mcmc"] = Field(
        description="Densification strategy: MCMC (better quality and half the memory of the "
        "default strategy in spike-01 §6.1)."
    )
    max_iterations: PositiveInt = Field(description="Training iterations.")
    max_gaussians: PositiveInt = Field(
        description="Cap on the number of Gaussians (MCMC cap_max); determines the VRAM."
    )
    max_image_edge_px: PositiveInt = Field(
        description="Longest edge of the training images (undistorted, downscaled)."
    )
    sh_degree: int = Field(ge=0, le=3, description="Spherical-harmonics degree of the colours.")
    holdout_every: int = Field(
        ge=2, description="Every n-th keyframe (name order) is held out for PSNR/SSIM."
    )
    overfit_warn_gap_db: float = Field(
        gt=0,
        description="Warn if the PSNR on training views exceeds the held-out PSNR by more "
        "(spike-01: 3.2 dB on a complete model, 5.9 dB on a fragment).",
    )
    oom_retry_max_gaussians: PositiveInt = Field(
        description="Gaussian cap of the one retry after running out of VRAM."
    )
    oom_retry_image_edge_px: PositiveInt = Field(
        description="Longest image edge of the retry after running out of VRAM."
    )
    timeout_s: PositiveInt = Field(
        description="Stop the training after this time (a hanging container holds the GPU lock)."
    )
    eval_at: list[PositiveInt] = Field(
        description="Extra held-out evaluations at these iterations (quality curve for `make "
        "bench`, KAN-27); empty: none. They only measure and do not change the result."
    )
    progress_every: PositiveInt = Field(
        default=100,
        description="The trainer writes its progress every this many iterations (KAN-93); "
        "does not change the result.",
    )
    eval_variants: list[SceneVariant] = Field(
        default=[],
        description="Phone scenes (compress settings) whose held-out PSNR/SSIM the trainer "
        "measures after SPZ quantisation (`make bench VARIANTS=...`, KAN-96); empty: none. "
        "They only measure and do not change the result.",
    )

    @model_validator(mode="after")
    def _smaller_retry(self) -> Self:
        if (
            self.oom_retry_max_gaussians >= self.max_gaussians
            or self.oom_retry_image_edge_px >= self.max_image_edge_px
        ):
            raise ValueError("oom_retry_* values must be smaller than the normal ones")
        return self


class CompressSettings(_Section):
    """Stage ``compress``: SPZ scene for playback on phones (KAN-42, Q-7)."""

    max_gaussians: PositiveInt = Field(
        description="Keep at most this many Gaussians (the most important ones); Q-7: 1.5 M."
    )
    min_opacity: float = Field(
        ge=0,
        lt=1,
        description="Drop Gaussians below this opacity first (invisible after 8-bit alpha).",
    )
    sh_degree: int = Field(
        ge=0,
        le=3,
        description="Spherical-harmonics degree in the SPZ file (lower = smaller and faster).",
    )
    sh1_bits: int = Field(
        default=5,
        ge=1,
        le=8,
        description="Bits per SH coefficient of degree 1 in the SPZ file (reference: 5).",
    )
    sh_rest_bits: int = Field(
        default=4,
        ge=1,
        le=8,
        description="Bits per SH coefficient of degrees 2 and 3 (reference: 4; KAN-96: costs "
        "~2 dB held-out PSNR at SH degree 3, 8 bits keep the trained detail).",
    )


class SearchSettings(_Section):
    detector_batch_size: PositiveInt


class StageEta(_Section):
    """Start estimate of one stage's runtime on the reference GPU (GTX 1060; KAN-53, KAN-93).

    ``fixed_s + per_video_s * video seconds + per_keyframe_s * keyframes + per_pair_s * matched
    image pairs + per_iteration_s * training iterations``. Keyframes come from ``ingest`` (before
    it ran: video seconds x ``ingest.keyframes_per_s``), pairs from the matcher of ``sfm``,
    iterations from ``splat.max_iterations``.
    """

    fixed_s: float = Field(ge=0, description="Seconds independent of the input.")
    per_video_s: float = Field(default=0, ge=0, description="Seconds per second of video.")
    per_keyframe_s: float = Field(default=0, ge=0, description="Seconds per keyframe.")
    per_pair_s: float = Field(
        default=0,
        ge=0,
        description="Seconds per image pair the matcher compares (exhaustive: K(K-1)/2, "
        "sequential: K x sequential_overlap).",
    )
    per_iteration_s: float = Field(default=0, ge=0, description="Seconds per training iteration.")
    phases: dict[str, float] = Field(
        default_factory=dict,
        description="Share of the stage's runtime per phase of its progress file, in order "
        "(sum 1). Empty: the stage reports no progress.",
    )
    curve: list[tuple[float, float]] = Field(
        default=[(0.0, 0.0), (1.0, 1.0)],
        description="Share of the runtime spent at a progress fraction, as points (progress, "
        "time) from progress 0 to (1, 1); linear in between. Training slows down while the "
        "Gaussians grow (spike-01 6.2), so time is not proportional to iterations.",
    )

    @model_validator(mode="after")
    def _valid(self) -> Self:
        if self.phases and abs(sum(self.phases.values()) - 1.0) > 1e-6:
            raise ValueError("phases must add up to 1")
        if any(weight <= 0 for weight in self.phases.values()):
            raise ValueError("phase weights must be positive")
        points = self.curve
        if len(points) < 2 or points[0][0] != 0 or points[-1] != (1.0, 1.0):
            raise ValueError("curve must run from progress 0 to (1, 1)")
        for (p0, t0), (p1, t1) in zip(points, points[1:], strict=False):
            if not (p1 > p0 and t1 >= t0) or not 0 <= t0 <= 1:
                raise ValueError("curve must increase")
        return self


class ServerSettings(_Section):
    """`drone-scan serve` (KAN-52): REST API and job queue; LAN only with `--lan` (KAN-54)."""

    host: str = Field(
        min_length=1,
        description="Listen address without --lan; only loopback (127.0.0.1, ::1, localhost). "
        "`serve --lan` binds the LAN address plus 127.0.0.1 with HTTPS (ADR-0013).",
    )
    port: int = Field(ge=1, le=65535)
    events_poll_s: float = Field(gt=0, description="Seconds between checks for new SSE events.")
    queue_poll_s: float = Field(gt=0, description="Seconds the idle queue waits for new jobs.")
    cancel_grace_s: float = Field(
        ge=0,
        description="Seconds a cancelled stage gets to write its manifest after SIGINT before "
        "it is killed.",
    )
    shutdown_grace_s: float = Field(
        ge=0,
        description="Seconds `serve` waits for open connections (SSE) on Ctrl+C before closing "
        "them and interrupting the running job.",
    )
    max_upload_gb: float = Field(gt=0, description="Largest accepted flight video in GiB.")
    upload_stale_h: float = Field(
        gt=0,
        description="Partial uploads (KAN-30) untouched for this many hours are removed at "
        "server start.",
    )
    upload_idle_timeout_s: float = Field(
        gt=0,
        description="Seconds without new bytes after which an upload request counts as "
        "interrupted (KAN-85); the bytes received so far are kept.",
    )
    oom_retry_profile: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9_]+$",
        description="Smaller profile the queue retries a stage with once after exit 30 "
        "(None: no retry).",
    )
    preview_profile: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9_]+$",
        description="Profile of a job started as a quick preview (KAN-100, ADR-0015; "
        "None: no preview).",
    )
    cleanup_after_job: bool = Field(
        default=False,
        description="Remove intermediate results (frames, COLMAP database, training data) after "
        "every successful job (KAN-64); the next job then recomputes all stages.",
    )
    lan_ca_days: int = Field(gt=0, description="Validity of the local LAN CA (days).")
    lan_cert_days: int = Field(
        gt=0, le=397, description="Validity of the server certificate (days; browsers: <= 397)."
    )
    lan_cert_renew_days: int = Field(
        ge=0, description="`lan cert` issues a new server certificate this many days before expiry."
    )
    lan_pair_ttl_min: float = Field(gt=0, description="Minutes a one-time pairing token is valid.")
    lan_session_days: float = Field(gt=0, description="Days a paired device stays paired.")
    lan_pair_failures_per_min: int = Field(
        gt=0, description="Failed pairing attempts per minute before /pair answers 429."
    )
    viewer_dir: Path | None = Field(
        default=None,
        description="Built PWA served under / (None: viewer/dist of this checkout; missing: "
        "API only). Env: DRONESCAN_SERVER__VIEWER_DIR.",
    )
    eta: dict[str, StageEta] = Field(
        default_factory=dict,
        description="Remaining-time estimate per stage (KAN-53, KAN-93). Corrected by the median "
        "ratio of measured to estimated runtime of earlier runs with the same profile and GPU.",
    )
    eta_gpu: dict[str, dict[str, float]] = Field(
        default_factory=dict,
        description="Runtime factor per stage relative to the reference GPU (GTX 1060), by GPU "
        "model name; the longest name contained in the GPU's name wins. Unknown GPU or "
        "stage: 1.",
    )
    eta_min_fraction: float = Field(
        default=0.03,
        gt=0,
        lt=1,
        description="Extrapolate a stage's runtime from its progress from this fraction on; "
        "before, the start estimate counts.",
    )
    eta_blend_until: float = Field(
        default=0.25,
        gt=0,
        le=1,
        description="Up to this progress the extrapolation is blended with the start estimate "
        "(weight rises linearly); afterwards only the measurement counts.",
    )
    progress_poll_s: float = Field(
        default=5.0, gt=0, description="Seconds between reads of the running stage's progress file."
    )
    progress_event_s: float = Field(
        default=60.0,
        gt=0,
        description="A new remaining time is sent at most this often, unless it changed by "
        "more than progress_event_change.",
    )
    progress_event_change: float = Field(
        default=0.1, gt=0, description="Relative change of the remaining time that is sent at once."
    )
    source_url: str = Field(
        default="https://github.com/RaoulusHPC/drone-scan",
        pattern=r"^https?://\S+$",
        description="Public source code of this server (AGPL-3.0 section 13), shown in the API "
        "and the viewer. Only a link, never fetched. Env: DRONESCAN_SERVER__SOURCE_URL.",
    )
    source_commit: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{7,40}$",
        description="Commit this build comes from (None: read from the checkout, if any). "
        "Env: DRONESCAN_SERVER__SOURCE_COMMIT.",
    )


class _EnvWithoutProfile(EnvSettingsSource):
    """Env source that ignores ``DRONESCAN_PROFILE`` and ``DRONESCAN_PREVIEW``.

    The profile name only *selects* the YAML file (see `load_settings`); it must
    not override the name of the profile that was actually loaded. Whether results are a
    preview belongs to the profile as well (KAN-100): an environment variable must not mark
    a full run as preview.
    """

    def __call__(self) -> dict[str, Any]:
        data = super().__call__()
        data.pop("profile", None)
        data.pop("preview", None)
        return data


DEFAULT_WORKER_IMAGE = "drone-scan/worker:0.1.0"  # same tag as in compose.yaml (checked by a test)


class Settings(BaseSettings):
    """Effective configuration of one pipeline run."""

    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    profile: str = DEFAULT_PROFILE
    preview: bool = Field(
        default=False,
        description="Results of this profile are a quick preview, not the full quality "
        "(KAN-100); the viewer marks them.",
    )
    vram_limit_gb: float = Field(
        gt=0,
        le=MAX_VRAM_LIMIT_GB,
        description="PyTorch allocator limit per process in GiB (CUDA context comes on top).",
    )
    gpu_device: int = Field(
        ge=0,
        description="nvidia-smi index of the GPU for containers started by stages and of the "
        "GPU lock taken by GPU stages (KAN-92); same variable (DRONESCAN_GPU_DEVICE) as "
        "compose.yaml.",
    )
    worker_image: str = Field(
        default=DEFAULT_WORKER_IMAGE,
        min_length=1,
        description="Docker image of the trainer (stage recon). Only `make bench WORKER_IMAGE=` "
        "sets another tag, so a branch build never replaces the shared one (KAN-96).",
    )
    gpu: GpuSettings
    ingest: IngestSettings
    sfm: SfmSettings
    calibration: CalibrationSettings
    splat: SplatSettings
    compress: CompressSettings
    search: SearchSettings
    server: ServerSettings

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Environment beats the profile values, which are passed as init kwargs.
        # No .env or secrets files: configuration stays explicit and offline.
        return (_EnvWithoutProfile(settings_cls), init_settings)


def _builtin_profiles_dir() -> Path:
    return Path(str(resources.files("dronescan.common") / "profiles"))


def available_profiles(profiles_dir: Path | None = None) -> list[str]:
    directory = profiles_dir or _builtin_profiles_dir()
    return sorted(p.stem for p in directory.glob("*.yaml"))


def _read_profile(name: str, profiles_dir: Path) -> dict[str, Any]:
    if not _PROFILE_NAME.fullmatch(name):
        raise ProfileError(
            f"Ungültiger Profilname '{name}'. Abhilfe: nur Kleinbuchstaben, Ziffern und '_' "
            f"verwenden, z. B. '{DEFAULT_PROFILE}'."
        )
    path = profiles_dir / f"{name}.yaml"
    if not path.is_file():
        known = ", ".join(available_profiles(profiles_dir)) or "keine"
        raise ProfileError(
            f"Profil '{name}' nicht gefunden. Verfügbare Profile: {known}. "
            f"Abhilfe: --profile bzw. {PROFILE_ENV_VAR} auf eines davon setzen."
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProfileError(
            f"Profil '{name}' ({path.name}) kann nicht gelesen werden: {exc}. "
            "Abhilfe: YAML-Syntax prüfen (Einrückung mit Leerzeichen, 'schlüssel: wert')."
        ) from exc
    if not isinstance(data, dict):
        raise ProfileError(
            f"Profil '{name}' ({path.name}) ist keine YAML-Zuordnung. "
            "Abhilfe: Schlüssel wie 'vram_limit_gb: 5.0' auf oberster Ebene angeben."
        )
    return data


def _merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """``base`` with ``override`` applied; nested mappings merge, everything else replaces."""
    merged = dict(base)
    for key, value in override.items():
        if value is None and isinstance(merged.get(key), dict):
            raise ProfileError(
                f"Abschnitt '{key}' ist leer und würde den geerbten Abschnitt löschen. "
                f"Abhilfe: unter '{key}:' die geänderten Werte eingerückt angeben oder die "
                "Zeile entfernen."
            )
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _resolve_profile(name: str, profiles_dir: Path, chain: tuple[str, ...] = ()) -> dict[str, Any]:
    """Profile data with ``extends: <base>`` resolved (KAN-100): the base profile's values,
    overridden by this file's values."""
    if name in chain:
        raise ProfileError(
            f"Profil '{chain[0]}': Zyklus in 'extends' ({' -> '.join((*chain, name))}). "
            "Abhilfe: 'extends' so ändern, dass kein Profil sich selbst erbt."
        )
    data = _read_profile(name, profiles_dir)
    base = data.pop("extends", None)
    if base is None:
        return data
    if not isinstance(base, str):
        raise ProfileError(
            f"Profil '{name}': 'extends' muss ein Profilname sein. "
            f"Abhilfe: z. B. 'extends: {DEFAULT_PROFILE}' angeben."
        )
    try:
        merged = _resolve_profile(base, profiles_dir, (*chain, name))
        return _merge(merged, data)
    except ProfileError as exc:
        if chain or "Zyklus" in str(exc):
            raise
        raise ProfileError(f"Profil '{name}' erbt von '{base}': {exc}") from exc


def load_settings(profile: str | None = None, profiles_dir: Path | None = None) -> Settings:
    """Load the effective settings for ``profile`` (see module docstring for priority)."""
    name = profile if profile is not None else os.environ.get(PROFILE_ENV_VAR) or DEFAULT_PROFILE
    data = _resolve_profile(name, profiles_dir or _builtin_profiles_dir())
    data["profile"] = name
    return Settings(**data)


def is_preview_profile(profile: str, profiles_dir: Path | None = None) -> bool:
    """Whether results of ``profile`` are a quick preview (KAN-100). A profile that does not
    load counts as full quality (its stages fail with the profile error anyway)."""
    try:
        return load_settings(profile, profiles_dir).preview
    except (ProfileError, ValidationError):
        return False


def describe_validation_error(exc: ValidationError, profile: str | None = None) -> str:
    """German, user-facing description of invalid settings with a concrete remedy."""
    lines = ["Ungültige Konfiguration:"]
    for error in exc.errors():
        path = [str(part) for part in error["loc"]]
        env_name = ENV_PREFIX + "__".join(p.upper() for p in path)
        lines.append(
            f"- {'.'.join(path)} = {error.get('input')!r}: {error['msg']}. "
            f"Abhilfe: Umgebungsvariable {env_name} korrigieren bzw. entfernen "
            f"oder den Wert im Profil '{profile or DEFAULT_PROFILE}' anpassen."
        )
    return "\n".join(lines)
