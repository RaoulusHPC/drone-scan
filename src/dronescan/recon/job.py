# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contract between stage ``recon`` (host) and the trainer in the worker container.

The stage writes a `TrainJob` as JSON, the trainer answers with a `TrainResult` JSON next to
the splat. Both sides import only this module and pydantic, so no PyTorch is needed on the host.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

JOB_NAME = "job.json"
RESULT_NAME = "metrics.json"
PLY_NAME = "scene.ply"


class TrainExit:
    """Exit codes of the trainer (same meaning as the stage contract)."""

    OK = 0
    ERROR = 1
    INPUT_MISSING = 10
    OOM = 30


RawAttribute = Literal["pos", "col", "sh", "alpha", "scale", "rot"]
RAW_FIELDS: dict[str, str] = {  # RawAttribute -> Splats field
    "pos": "means",
    "col": "sh0",
    "sh": "sh_rest",
    "alpha": "opacity_logits",
    "scale": "log_scales",
    "rot": "quats_wxyz",
}


class SceneVariant(BaseModel):
    """Settings of a phone scene (stage ``compress``) measured after training (KAN-96)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,39}$")
    min_opacity: float = Field(ge=0, lt=1)
    max_gaussians: PositiveInt
    sh_degree: int = Field(ge=0, le=3)
    sh1_bits: int = Field(default=5, ge=1, le=8)  # SH precision, = export.spz.SH1_BITS (test)
    sh_rest_bits: int = Field(default=4, ge=1, le=8)
    # attributes taken unquantised (diagnosis: which part of the SPZ quantisation costs quality)
    raw: list[RawAttribute] = []


class TrainJob(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: str
    vram_limit_gb: float = Field(gt=0)
    iterations: PositiveInt
    max_gaussians: PositiveInt
    max_image_edge_px: PositiveInt
    sh_degree: int = Field(ge=0, le=3)
    holdout_every: int = Field(ge=2)
    packed: bool = False
    seed: int = 0
    eval_at: list[PositiveInt] = []  # extra held-out evaluations during training (quality curve)
    # phone scenes (pruned, SH reduced, SPZ-quantised) evaluated on the held-out views (KAN-96)
    eval_variants: list[SceneVariant] = []
    log_every: PositiveInt = 500
    progress_every: PositiveInt = 100  # progress file for the remaining time (KAN-93)

    def to_json(self) -> str:
        """``job.json``; fields added after the image tag was set only when used, so an older
        worker image (``extra="forbid"``) still reads the job of a normal run."""
        return self.model_dump_json(indent=2, exclude=_unused(self, LATER_JOB_FIELDS))


class Evaluation(BaseModel):
    step: int
    psnr_db: float
    ssim: float
    gaussians: int
    seconds: float


class VariantEvaluation(BaseModel):
    """Held-out quality of one phone scene as the viewer gets it (after SPZ decoding)."""

    name: str
    gaussians: int
    spz_bytes: int
    psnr_db: float
    ssim: float


class TrainResult(BaseModel):
    """``metrics.json`` of the trainer. Numbers only, no image content."""

    model_config = ConfigDict(extra="forbid")

    ok: bool
    error: str | None = None
    vram_limit_gb: float
    device: str | None = None
    capability: list[int] = []
    iterations: int = 0
    max_gaussians: int = 0
    image_edge_px: int = 0
    packed: bool = False
    images_train: int = 0
    images_holdout: int = 0
    init_points: int = 0  # points of the SfM cloud
    init_points_used: int = 0  # after thinning to max_gaussians
    gaussians: int = 0
    psnr_db: float | None = None  # mean over the held-out frames
    ssim: float | None = None
    train_psnr_db: float | None = None  # mean over a sample of training views
    train_seconds: float = 0.0
    seconds_per_iteration: float | None = None
    peak_allocated_mib: float | None = None
    peak_reserved_mib: float | None = None
    curve: list[Evaluation] = []
    variants: list[VariantEvaluation] = []
    variants_error: str | None = None  # measuring the phone scenes failed (model still ok)

    def to_json(self, **kwargs: Any) -> str:
        """``metrics.json``; fields added after the image tag was set only when used, so an
        older host (``extra="forbid"``) still reads the result of a normal run (KAN-96)."""
        exclude = _unused(self, LATER_RESULT_FIELDS) | set(kwargs.pop("exclude", set()))
        return self.model_dump_json(exclude=exclude, **kwargs)


# Fields that newer code added to the contract; an image or host from before does not know them.
LATER_JOB_FIELDS = frozenset({"eval_variants"})
LATER_RESULT_FIELDS = frozenset({"variants", "variants_error"})


def _unused(model: BaseModel, fields: frozenset[str]) -> set[str]:
    return {name for name in fields if not getattr(model, name)}
