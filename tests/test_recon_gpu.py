# SPDX-License-Identifier: AGPL-3.0-or-later
"""Trainer of stage `recon` on the real GPU (KAN-41): runs in the worker-test container.

`make test-gpu` starts these tests with PyTorch and gsplat on the GTX 1060 (fp32) and the
5.0 GiB allocator limit. The scene is synthetic (random Gaussians rendered by gsplat), never
a real recording.
"""

from __future__ import annotations

import importlib.util
import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from dronescan.recon.job import SceneVariant, TrainExit, TrainJob, TrainResult
from dronescan.recon.scene import read_ply_header

pytestmark = [
    pytest.mark.gpu,
    pytest.mark.torch,
    pytest.mark.skipif(
        importlib.util.find_spec("gsplat") is None, reason="PyTorch/gsplat not installed"
    ),
]
GIB_MIB = 1024
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def scene(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """12 views of 400 coloured Gaussians, 320x240, PINHOLE text model + raw RGB."""
    from tools.spike01.synth_scene import write_scene

    out = tmp_path_factory.mktemp("synthetic") / "scene"
    write_scene(out)
    return out


def train(tmp_path: Path, scene: Path, **values: object) -> tuple[int, TrainResult, Path]:
    job = TrainJob(
        profile="low_vram_6gb",
        vram_limit_gb=5.0,
        iterations=300,
        max_gaussians=800,
        max_image_edge_px=320,
        sh_degree=1,
        holdout_every=4,
        log_every=100,
    ).model_copy(update=values)
    (tmp_path / "job.json").write_text(job.model_dump_json())
    out = tmp_path / "out"
    proc = subprocess.run(
        [sys.executable, "-m", "dronescan.recon.train", "--scene", str(scene)]
        + ["--raw", str(scene / "raw"), "--job", str(tmp_path / "job.json"), "--out", str(out)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    metrics = out / "metrics.json"
    if not metrics.is_file():  # the trainer died before writing its result: show why
        pytest.fail(_died(proc))
    result = TrainResult.model_validate_json(metrics.read_text())
    return proc.returncode, result, out


def _died(proc: subprocess.CompletedProcess[str], lines: int = 40) -> str:
    """Exit code (signal name if killed) and the end of stderr/stdout of a trainer that wrote
    no metrics.json (one-off failure in make test-gpu, KAN-100)."""
    code = proc.returncode
    reason = f"Signal {signal.Signals(-code).name}" if code < 0 else f"Exitcode {code}"
    tail = "\n".join((proc.stderr or "").splitlines()[-lines:])
    out = "\n".join((proc.stdout or "").splitlines()[-lines:])
    return f"Trainer ohne metrics.json beendet ({reason}).\nstderr:\n{tail}\nstdout:\n{out}"


def test_trainer_learns_a_synthetic_scene_within_the_limit(tmp_path: Path, scene: Path) -> None:
    """Given a synthetic scene (12 views, every 4th held out),
    When the trainer runs 300 MCMC iterations on the GPU (fp32, 5.0 GiB limit),
    Then held-out PSNR/SSIM show it learned the scene, the quality curve rises, the PLY holds
    every Gaussian and the allocator peak stays far below the limit.
    """
    code, result, out = train(tmp_path, scene, eval_at=[100, 200])

    assert code == TrainExit.OK, result.error
    assert result.ok and tuple(result.capability) >= (6, 1)
    assert (result.images_train, result.images_holdout) == (9, 3)
    assert result.psnr_db is not None and result.psnr_db > 22.0
    assert result.ssim is not None and result.ssim > 0.85
    assert [point.step for point in result.curve] == [100, 200]
    assert result.curve[0].psnr_db < result.curve[1].psnr_db <= result.psnr_db + 0.5
    vertices, names = read_ply_header(out / "scene.ply")
    assert vertices == result.gaussians > 0
    assert names.count("f_rest_0") == 1 and "f_rest_8" in names  # SH degree 1: 3 x 3 rest
    # a normal run writes only fields the host of the shared image knows (KAN-96)
    contract = json.loads((ROOT / "tests" / "golden" / "train_contract_0.1.0.json").read_text())
    assert set(json.loads((out / "metrics.json").read_text())) <= set(contract["TrainResult"])
    assert result.peak_reserved_mib is not None and result.peak_reserved_mib < 5.0 * GIB_MIB


def test_trainer_downscales_to_the_requested_edge(tmp_path: Path, scene: Path) -> None:
    """Given 320x240 images and max_image_edge_px=160 (OOM retry size),
    When the trainer runs with packed rendering,
    Then it trains on 160x120 images and still learns.
    """
    code, result, _ = train(tmp_path, scene, max_image_edge_px=160, packed=True)

    assert code == TrainExit.OK, result.error
    assert result.image_edge_px == 160 and result.packed
    assert result.psnr_db is not None and result.psnr_db > 20.0


def test_out_of_memory_exits_30(tmp_path: Path, scene: Path) -> None:
    """Given an allocator limit far below what training needs (0.01 GiB),
    When the trainer runs,
    Then it exits with 30 and metrics.json says out of memory, so the stage can retry.
    """
    code, result, out = train(tmp_path, scene, vram_limit_gb=0.01)

    assert code == TrainExit.OOM
    assert not result.ok and "memory" in (result.error or "").lower()
    assert not (out / "scene.ply").exists()


def test_missing_scene_exits_10(tmp_path: Path) -> None:
    """Given a scene directory without COLMAP files,
    When the trainer runs,
    Then it exits with 10 (input missing) and writes metrics.json with ok=false.
    """
    empty = tmp_path / "empty"
    (empty / "raw").mkdir(parents=True)

    code, result, _ = train(tmp_path, empty)

    assert code == TrainExit.INPUT_MISSING
    assert not result.ok and result.error


def test_start_memory_does_not_grow_with_the_point_cloud(tmp_path: Path) -> None:
    """Given 400 000 SfM points (a large room) and a 1.0 GiB allocator limit,
    When the Gaussians are initialised (nearest-neighbour search, vram-guard B1),
    Then it fits: the search is chunked by a byte budget, not by a fixed point count.
    """
    import torch

    from dronescan.common.config import load_settings
    from dronescan.common.gpu import apply_vram_limit
    from dronescan.recon import train as trainer

    apply_vram_limit(load_settings().model_copy(update={"vram_limit_gb": 1.0}))
    torch.cuda.reset_peak_memory_stats()
    generator = torch.Generator().manual_seed(0)
    data = trainer.Data(
        views=[],
        viewmats=torch.empty(0),
        intrinsics=torch.empty(0),
        images=[],
        points=torch.rand(400_000, 3, generator=generator) * 10,
        colors=torch.rand(400_000, 3, generator=generator),
        scene_scale=10.0,
    )

    try:
        params = trainer.init_splats(data, sh_degree=3, device=torch.device("cuda"))
        peak_mib = torch.cuda.max_memory_allocated() / 1024**2
        assert len(params["means"]) == 400_000
        assert torch.isfinite(params["scales"]).all()
        assert peak_mib < trainer.NEIGHBOUR_BUDGET_BYTES / 1024**2 + 400  # budget + parameters
        del params
    finally:
        torch.cuda.empty_cache()
        apply_vram_limit(load_settings())  # back to the limit of `make test-gpu`


def test_start_points_are_thinned_to_the_cap() -> None:
    """Given more SfM points than max_gaussians,
    When they are limited,
    Then exactly max_gaussians remain, the same ones for the same seed (vram-guard W1).
    """
    import torch

    from dronescan.recon import train as trainer

    def data() -> trainer.Data:
        points = torch.arange(3000, dtype=torch.float32).repeat(3, 1).T
        return trainer.Data([], torch.empty(0), torch.empty(0), [], points, points / 3000, 1.0)

    first, second = data(), data()
    trainer.limit_points(first, 1000, seed=0)
    trainer.limit_points(second, 1000, seed=0)

    assert len(first.points) == 1000 == len(first.colors)
    assert torch.equal(first.points, second.points)
    assert torch.allclose(first.colors * 3000, first.points)  # rows stay paired (float /3000)


def test_neighbour_search_is_fast_and_close_for_large_clouds() -> None:
    """Given a room-like cloud above the exact-search size (walls of a 5 x 4 x 2.6 m box),
    When the neighbour distances for the initial Gaussian size are computed,
    Then the Morton-window search matches the exact one closely (median ratio ~1) and
    1.5 M points take seconds, not the ~20 min of the O(P²) search (KAN-41 test-gpu run).
    """
    import time

    import torch

    from dronescan.recon import train as trainer

    generator = torch.Generator().manual_seed(0)
    room = torch.tensor([5.0, 4.0, 2.6])

    def cloud(count: int) -> torch.Tensor:
        points = torch.rand(count, 3, generator=generator) * room
        axis = torch.randint(0, 3, (count,), generator=generator)
        side = torch.randint(0, 2, (count,), generator=generator).float()
        points[torch.arange(count), axis] = side * room[axis]
        return points.cuda()

    points = cloud(trainer.EXACT_KNN_MAX_POINTS + 20_000)
    exact = trainer._exact_neighbours(points, 3).pow(2).mean(1).sqrt()
    approx = trainer.neighbour_distances(points, 3).pow(2).mean(1).sqrt()
    ratio = approx / exact
    # the window search never finds closer points; "exact" has fp32 rounding (matmul form)
    assert ratio.quantile(0.01) > 0.95
    assert ratio.median() < 1.05 and ratio.quantile(0.9) < 1.5

    large = cloud(1_500_000)
    torch.cuda.synchronize()
    started = time.perf_counter()
    distances = trainer.neighbour_distances(large, 3)
    torch.cuda.synchronize()
    assert time.perf_counter() - started < 60
    assert torch.isfinite(distances).all()


def test_extra_evaluations_only_measure(tmp_path: Path, scene: Path) -> None:
    """Given two runs with the same seed, one without and one with eval_at (KAN-27)
    When both train the synthetic scene
    Then the final held-out quality and the Gaussian count agree within GPU noise (the
    evaluations do not touch the optimiser or the random generator), and only the second
    run has a curve."""
    (tmp_path / "plain").mkdir()
    (tmp_path / "curve").mkdir()
    code_plain, plain, _ = train(tmp_path / "plain", scene, eval_at=[])
    code_curve, with_curve, _ = train(tmp_path / "curve", scene, eval_at=[100, 200])

    assert code_plain == code_curve == TrainExit.OK
    assert plain.curve == [] and len(with_curve.curve) == 2
    assert plain.psnr_db is not None and with_curve.psnr_db is not None
    assert abs(plain.psnr_db - with_curve.psnr_db) < 0.5  # atomics in the backward pass
    assert plain.gaussians == with_curve.gaussians


def test_result_is_written_when_the_peak_counters_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a failed run after which reading the CUDA peak counters raises as well
    (sticky CUDA error),
    When the trainer ends,
    Then metrics.json still holds the error instead of the trainer dying without a result.
    """
    import torch

    from dronescan.recon import train as trainer

    def broken() -> int:
        raise RuntimeError("CUDA error: an illegal memory access was encountered")

    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "is_initialized", lambda: True)
    monkeypatch.setattr(torch.cuda, "max_memory_allocated", broken)
    job = tmp_path / "job.json"
    job.write_text(
        TrainJob(
            profile="low_vram_6gb",
            vram_limit_gb=5.0,
            iterations=10,
            max_gaussians=100,
            max_image_edge_px=64,
            sh_degree=0,
            holdout_every=4,
        ).model_dump_json()
    )
    out = tmp_path / "out"

    code = trainer.main(
        ["--scene", str(tmp_path / "fehlt"), "--raw", str(tmp_path / "fehlt"), "--job", str(job)]
        + ["--out", str(out)]
    )

    assert code == TrainExit.INPUT_MISSING
    result = TrainResult.model_validate_json((out / "metrics.json").read_text())
    assert not result.ok and result.error and result.peak_allocated_mib is None


def test_trainer_measures_phone_scenes_after_spz_quantisation(tmp_path: Path, scene: Path) -> None:
    """Given phone scenes: the profile's (SH 1), SH 0, one capped to 100 Gaussians and one
    without SPZ quantisation
    When the trainer runs with eval_variants (KAN-96)
    Then each gets held-out PSNR/SSIM of the SPZ-decoded scene: the full one stays close to the
    trained model (8-bit quantisation only), fewer Gaussians cost quality, and the scene and
    peak stay within the limit."""
    variants = [
        SceneVariant(name="sh1", min_opacity=0.005, max_gaussians=1_500_000, sh_degree=1),
        SceneVariant(name="sh0", min_opacity=0.005, max_gaussians=1_500_000, sh_degree=0),
        SceneVariant(name="cap100-sh1", min_opacity=0.005, max_gaussians=100, sh_degree=1),
        SceneVariant(
            name="raw-sh1",
            min_opacity=0.005,
            max_gaussians=1_500_000,
            sh_degree=1,
            raw=["pos", "col", "sh", "alpha", "scale", "rot"],
        ),
    ]

    code, result, _ = train(tmp_path, scene, eval_variants=variants)

    assert code == TrainExit.OK, result.error
    assert result.psnr_db is not None
    full, sh0, capped, raw = result.variants
    assert [v.name for v in result.variants] == ["sh1", "sh0", "cap100-sh1", "raw-sh1"]
    assert abs(raw.psnr_db - result.psnr_db) < 0.1  # without quantisation: only pruning
    assert 0 < full.gaussians <= result.gaussians and capped.gaussians == 100
    assert abs(full.psnr_db - result.psnr_db) < 1.0
    assert capped.psnr_db < full.psnr_db - 1.0
    assert sh0.spz_bytes < full.spz_bytes
    assert all(0 < v.ssim <= 1 for v in result.variants)
    assert result.peak_reserved_mib is not None and result.peak_reserved_mib < 5.0 * GIB_MIB
    print(f"\nvariants: {[v.model_dump() for v in result.variants]}, model {result.psnr_db}")


def test_a_variant_without_visible_gaussians_keeps_the_model(tmp_path: Path, scene: Path) -> None:
    """Given a phone scene whose opacity threshold drops every Gaussian (reviewer KAN-96)
    When the trainer measures it after training
    Then the training still succeeds (exit 0, scene.ply written) and only variants_error names
    the failed measurement; the variant before it is kept."""
    variants = [
        SceneVariant(name="sh1", min_opacity=0.005, max_gaussians=1_500_000, sh_degree=1),
        SceneVariant(name="op0.9999", min_opacity=0.9999, max_gaussians=1_500_000, sh_degree=1),
    ]

    code, result, out = train(tmp_path, scene, eval_variants=variants)

    assert code == TrainExit.OK and result.ok, result.error
    assert (out / "scene.ply").is_file()
    assert [v.name for v in result.variants] == ["sh1"]
    assert result.variants_error is not None and "no visible Gaussians" in result.variants_error


def test_out_of_memory_while_measuring_does_not_repeat_the_training(
    tmp_path: Path, scene: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a trainer whose phone-scene measurement runs out of GPU memory
    When it finishes training (in-process, same code as the container)
    Then it exits 0 with ok=True and variants_error "out of memory": the stage does not take
    it for an OOM of the training and does not retrain with the smaller values."""
    import torch

    from dronescan.recon import train as trainer

    def oom(*_args: object) -> None:
        raise torch.cuda.OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB")

    monkeypatch.setattr(trainer, "evaluate_variants", oom)
    variants = [SceneVariant(name="sh1", min_opacity=0.005, max_gaussians=1_500_000, sh_degree=1)]
    job = TrainJob(
        profile="low_vram_6gb",
        vram_limit_gb=5.0,
        iterations=100,
        max_gaussians=800,
        max_image_edge_px=320,
        sh_degree=1,
        holdout_every=4,
        eval_variants=variants,
    )
    (tmp_path / "job.json").write_text(job.to_json())
    out = tmp_path / "out"

    code = trainer.main(
        ["--scene", str(scene), "--raw", str(scene / "raw")]
        + ["--job", str(tmp_path / "job.json"), "--out", str(out)]
    )

    result = TrainResult.model_validate_json((out / "metrics.json").read_text())
    assert code == TrainExit.OK and result.ok
    assert result.variants == [] and result.variants_error == "out of memory"
