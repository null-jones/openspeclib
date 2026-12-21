"""Tests for the RGL-EPFL .bsdf reader and the hemispherical integration.

Physics oracles are independent of the implementation: a Lambertian BRDF of albedo ``a``
integrates to exactly ``a``; a Gaussian lobe in half-vector angle has a one-dimensional
integral computed here by plain trapezoid quadrature. The synthetic files come from
``rgl_epfl_synth`` (its warp is built from the definition of the warp, not from the code
under test).
"""

import math
import struct
from pathlib import Path

import numpy as np
import pytest
from numpy.typing import NDArray
from rgl_epfl_synth import make_bsdf, write_tensor_file

from openspeclib.loaders.rgl_epfl_bsdf import (
    BsdfError,
    SpectralBsdf,
    directional_hemispherical_reflectance,
    read_bsdf,
    read_tensor_file,
)

ALBEDOS = (0.1, 0.5, 0.9)


def _lambertian(wi: NDArray, wo: NDArray, w: int) -> NDArray:
    """f_r cos(theta_o) of a Lambertian surface (albedo per wavelength index)."""
    return ALBEDOS[w] / math.pi * np.clip(wo[:, 2], 0.0, None)


def _generic_density(tm: NDArray, pr: NDArray, ti: float) -> NDArray:
    """A positive density that depends on theta_i (like a real VNDF does)."""
    return 0.3 + np.sin(tm) * np.sqrt(tm) * (1.0 + 0.3 * np.cos(pr) * (1.0 + ti))


# 9 incidence slices 11.25 degrees apart, about the spacing of the real files (8 slices).
GRID_DEG = tuple(float(x) for x in np.linspace(0.0, 89.99, 9))


@pytest.fixture(scope="module")
def lambertian_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("lamb") / "lambertian_spec.bsdf"
    make_bsdf(path, _lambertian, _generic_density, theta_i_deg=GRID_DEG)
    return path


class TestLambertian:
    """AC: a Lambertian BRDF of albedo a gives a."""

    # The spectra table has 33 cells per axis and is interpolated bilinearly, so the
    # integral carries an O(h^2) tabulation error. Measured on this file: <= 0.1 % at grid
    # angles; 0.5 % leaves a margin of 5x.
    @pytest.mark.parametrize("theta_i_deg", [GRID_DEG[0], GRID_DEG[2], GRID_DEG[5]])
    def test_grid_angles(self, lambertian_file: Path, theta_i_deg: float) -> None:
        bsdf = read_bsdf(lambertian_file)
        r = directional_hemispherical_reflectance(bsdf, theta_i_deg)
        assert r.values == pytest.approx(ALBEDOS, rel=5e-3, abs=0)

    # Between grid slices the reader interpolates linearly in theta_i, which adds an error
    # that grows with the slice spacing (measured at this 11.25 degree spacing: 0.3 % at
    # 15 and 75 degrees; with 5 slices, 22 degrees apart, it reaches 2 %). 1 % bound.
    @pytest.mark.parametrize("theta_i_deg", [15.0, 45.0, 75.0])
    def test_off_grid_angles(self, lambertian_file: Path, theta_i_deg: float) -> None:
        bsdf = read_bsdf(lambertian_file)
        r = directional_hemispherical_reflectance(bsdf, theta_i_deg)
        assert r.values == pytest.approx(ALBEDOS, rel=1e-2, abs=0)


class TestQuadratureError:
    """The grid quadrature itself converges far below the tabulation error."""

    def test_error_estimate_is_small_and_shrinks(self, lambertian_file: Path) -> None:
        bsdf = read_bsdf(lambertian_file)
        coarse = directional_hemispherical_reflectance(bsdf, GRID_DEG[3], n_u=32, n_v=64)
        fine = directional_hemispherical_reflectance(bsdf, GRID_DEG[3], n_u=512, n_v=1024)
        # Measured 5e-6 at the default grid; a Monte-Carlo-free deterministic bound.
        assert fine.max_abs_difference < 1e-4
        assert fine.max_abs_difference < coarse.max_abs_difference
        # the fine and coarse grids agree to well inside the tabulation tolerance
        assert fine.values == pytest.approx(coarse.values, abs=2e-3)

    def test_deterministic(self, lambertian_file: Path) -> None:
        bsdf = read_bsdf(lambertian_file)
        a = directional_hemispherical_reflectance(bsdf, 20.0, n_u=64, n_v=128)
        b = directional_hemispherical_reflectance(bsdf, 20.0, n_u=64, n_v=128)
        assert np.array_equal(a.values, b.values)


def _gaussian_lobe(sigma_rad: float):  # type: ignore[no-untyped-def]
    amp = 0.5

    def brdf(wi: NDArray, wo: NDArray, w: int) -> NDArray:
        wm = wi + wo
        wm = wm / np.linalg.norm(wm, axis=1)[:, None]
        theta_m = np.arccos(np.clip(wm[:, 2], -1.0, 1.0))
        return np.where(wo[:, 2] > 0.0, amp * np.exp(-(theta_m**2) / (2.0 * sigma_rad**2)), 0.0)

    def density(tm: NDArray, pr: NDArray, ti: float) -> NDArray:
        # concentrate the sample cells in the lobe, as a real adaptive VNDF does
        return 0.02 + np.exp(-(tm**2) / (2.0 * sigma_rad**2)) * np.sin(tm) * np.sqrt(tm)

    xs = np.linspace(0.0, math.pi / 4, 400_001)
    integrand = np.exp(-(xs**2) / (2.0 * sigma_rad**2)) * np.cos(xs) * np.sin(xs)
    # normal incidence: dw_o = 4 cos(theta_m) dw_m, theta_o = 2 theta_m < 90 deg
    exact = 8.0 * math.pi * amp * float(np.trapezoid(integrand, xs))
    return brdf, density, exact


class TestGlossyLobe:
    """AC: a specular-like lobe is integrated; its error grows as the lobe narrows."""

    # Tabulation error of a lobe on the 33 x 33 spectra grid, measured at normal
    # incidence: 0.4 %, 0.7 %, 1.7 %, 4.9 % for widths 0.2, 0.1, 0.05, 0.02 rad (11.5,
    # 5.7, 2.9, 1.1 degrees of half-vector angle). The bounds are about 2x the measured.
    @pytest.mark.parametrize(
        ("sigma_rad", "rel_bound"), [(0.2, 0.01), (0.1, 0.015), (0.05, 0.035), (0.02, 0.10)]
    )
    def test_lobe_matches_one_dimensional_quadrature(
        self, tmp_path: Path, sigma_rad: float, rel_bound: float
    ) -> None:
        brdf, density, exact = _gaussian_lobe(sigma_rad)
        path = tmp_path / "lobe_spec.bsdf"
        make_bsdf(
            path, brdf, density, theta_i_deg=(0.0, 45.0, 89.99), wavelengths_nm=(500.0, 600.0)
        )
        r = directional_hemispherical_reflectance(read_bsdf(path), 0.0)
        assert r.values[0] == pytest.approx(exact, rel=rel_bound, abs=0)
        assert r.max_abs_difference < 1e-4


def _valid_fields() -> dict[str, NDArray]:
    return {
        "description": np.frombuffer(b"x", dtype=np.uint8),
        "phi_i": np.array([0.0], dtype=np.float32),
        "theta_i": np.array([0.0, 1.0], dtype=np.float32),
        "wavelengths": np.array([500.0, 600.0], dtype=np.float32),
        "ndf": np.ones((2, 4), dtype=np.float32),
        "sigma": np.ones((2, 4), dtype=np.float32),
        "vndf": np.ones((1, 2, 4, 4), dtype=np.float32),
        "luminance": np.ones((1, 2, 3, 3), dtype=np.float32),
        "spectra": np.ones((1, 2, 2, 3, 3), dtype=np.float32),
        "jacobian": np.array([1], dtype=np.uint8),
    }


class TestReader:
    def test_round_trip(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, _valid_fields())
        fields = read_tensor_file(path)
        assert set(fields) == set(_valid_fields())
        assert fields["spectra"].shape == (1, 2, 2, 3, 3)
        bsdf = read_bsdf(path)
        assert isinstance(bsdf, SpectralBsdf)
        assert bsdf.wavelengths_nm.tolist() == [500.0, 600.0]
        assert bsdf.description == "x"

    def test_bad_header(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        path.write_bytes(b"not a tensor file at all, but long enough to pass the size check")
        with pytest.raises(BsdfError, match="bad header"):
            read_tensor_file(path)

    def test_tiny_file(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        path.write_bytes(b"tensor_file")
        with pytest.raises(BsdfError, match="bad header"):
            read_tensor_file(path)

    def test_unknown_version(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, _valid_fields())
        raw = bytearray(path.read_bytes())
        raw[12:14] = b"\x02\x00"
        path.write_bytes(raw)
        with pytest.raises(BsdfError, match="version"):
            read_tensor_file(path)

    def test_truncated_data(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, _valid_fields())
        path.write_bytes(path.read_bytes()[:-20])
        with pytest.raises(BsdfError, match="outside"):
            read_tensor_file(path)

    def test_truncated_field_table(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, _valid_fields())
        path.write_bytes(path.read_bytes()[:40])
        with pytest.raises(BsdfError):
            read_tensor_file(path)

    def test_too_many_fields(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        path.write_bytes(b"tensor_file\x00\x01\x00" + struct.pack("<I", 10_000))
        with pytest.raises(BsdfError, match="fields"):
            read_tensor_file(path)

    def _one_field(self, *, ndim: int, dtype: int, offset: int, shape: tuple[int, ...]) -> bytes:
        name = b"f"
        return (
            b"tensor_file\x00\x01\x00"
            + struct.pack("<I", 1)
            + struct.pack("<H", len(name))
            + name
            + struct.pack("<HBQ", ndim, dtype, offset)
            + struct.pack(f"<{len(shape)}Q", *shape)
            + b"\x00" * 16
        )

    def test_offset_outside_file(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        path.write_bytes(self._one_field(ndim=1, dtype=10, offset=10**12, shape=(2,)))
        with pytest.raises(BsdfError, match="outside"):
            read_tensor_file(path)

    def test_unknown_dtype(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        path.write_bytes(self._one_field(ndim=1, dtype=99, offset=50, shape=(2,)))
        with pytest.raises(BsdfError, match="dtype"):
            read_tensor_file(path)

    def test_huge_shape(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        path.write_bytes(self._one_field(ndim=2, dtype=10, offset=50, shape=(10**9, 10**9)))
        with pytest.raises(BsdfError, match="implausible"):
            read_tensor_file(path)

    def test_rank_too_large(self, tmp_path: Path) -> None:
        path = tmp_path / "a.bsdf"
        path.write_bytes(self._one_field(ndim=60, dtype=10, offset=50, shape=()))
        with pytest.raises(BsdfError, match="rank"):
            read_tensor_file(path)

    def test_missing_field(self, tmp_path: Path) -> None:
        fields = _valid_fields()
        del fields["sigma"]
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, fields)
        with pytest.raises(BsdfError, match="missing field 'sigma'"):
            read_bsdf(path)

    def test_wrong_dtype(self, tmp_path: Path) -> None:
        fields = _valid_fields()
        fields["wavelengths"] = np.array([1, 2], dtype=np.uint8)
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, fields)
        with pytest.raises(BsdfError, match="wavelengths"):
            read_bsdf(path)

    def test_anisotropic_rejected(self, tmp_path: Path) -> None:
        fields = _valid_fields()
        fields["phi_i"] = np.array([0.0, 1.0, 2.0, 3.0], dtype=np.float32)
        fields["vndf"] = np.ones((4, 2, 4, 4), dtype=np.float32)
        fields["luminance"] = np.ones((4, 2, 3, 3), dtype=np.float32)
        fields["spectra"] = np.ones((4, 2, 2, 3, 3), dtype=np.float32)
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, fields)
        with pytest.raises(BsdfError, match="anisotropic"):
            read_bsdf(path)

    def test_non_increasing_wavelengths(self, tmp_path: Path) -> None:
        fields = _valid_fields()
        fields["wavelengths"] = np.array([600.0, 500.0], dtype=np.float32)
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, fields)
        with pytest.raises(BsdfError, match="strictly increasing"):
            read_bsdf(path)

    def test_inconsistent_shapes(self, tmp_path: Path) -> None:
        fields = _valid_fields()
        fields["spectra"] = np.ones((1, 2, 5, 3, 3), dtype=np.float32)
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, fields)
        with pytest.raises(BsdfError, match="inconsistent"):
            read_bsdf(path)

    def test_negative_vndf_rejected(self, tmp_path: Path) -> None:
        fields = _valid_fields()
        fields["vndf"] = -np.ones((1, 2, 4, 4), dtype=np.float32)
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, fields)
        with pytest.raises(BsdfError, match="vndf"):
            read_bsdf(path)


class TestArguments:
    def test_incidence_range(self, lambertian_file: Path) -> None:
        bsdf = read_bsdf(lambertian_file)
        with pytest.raises(BsdfError, match="theta_i_deg"):
            directional_hemispherical_reflectance(bsdf, 90.0)
        with pytest.raises(BsdfError, match="theta_i_deg"):
            directional_hemispherical_reflectance(bsdf, -1.0)

    def test_grid_too_small(self, lambertian_file: Path) -> None:
        with pytest.raises(BsdfError, match="at least 8"):
            directional_hemispherical_reflectance(read_bsdf(lambertian_file), 0.0, n_u=4)

    def test_empty_vndf_slice(self, tmp_path: Path) -> None:
        fields = _valid_fields()
        fields["vndf"] = np.zeros((1, 2, 4, 4), dtype=np.float32)
        path = tmp_path / "a.bsdf"
        write_tensor_file(path, fields)
        with pytest.raises(BsdfError, match="no mass"):
            directional_hemispherical_reflectance(read_bsdf(path), 0.0, n_u=16, n_v=16)
