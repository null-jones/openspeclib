"""Reader and hemispherical integrator for RGL-EPFL spectral ``*_spec.bsdf`` files.

The RGL-EPFL Material Database (Dupuy and Jakob 2018, ACM Trans. Graph. 37(6),
doi:10.1145/3272127.3275059) stores each material as a spectral BRDF in the
"adaptive parameterization" of that paper. OpenSpecLib stores spectra, not
BRDFs, so this module turns a BRDF into the **directional-hemispherical
reflectance** at a chosen incidence angle (Schaepman-Strub et al. 2006: a
directional illumination, the radiance of the whole outgoing hemisphere
collected):

    rho(theta_i, lambda) = integral over the hemisphere of f_r(w_i, w_o, lambda) cos(theta_o) dw_o

This is the reflectance an integrating sphere measures, which is also how
OpenSpecLib labels such spectra (``directional_hemispherical``).

File layout (the "tensor_file" container, version 1.0, as read by the
authors' reference loader ``powitacq.inl``, which was read but not run). All
integers are little-endian:

* 12 bytes ``tensor_file`` + NUL, 2 version bytes ``1 0``, ``uint32`` field count;
* per field: ``uint16`` name length, the name, ``uint16`` ndim, ``uint8``
  dtype, ``uint64`` data offset, ``ndim`` x ``uint64`` sizes. The data of every
  field sits at its offset in the file (C order).

dtype codes: 1 uint8, 2 int8, 3 uint16, 4 int16, 5 uint32, 6 int32, 7 uint64,
8 int64, 9 float16, 10 float32, 11 float64. The reader here validates every
length and offset against the file size before touching data and never
executes anything from the file.

Fields: ``description`` (uint8 text), ``theta_i`` and ``phi_i`` (float32,
radians, the incidence grid), ``wavelengths`` (float32, nm), ``ndf``,
``sigma`` (2-D float32), ``vndf`` and ``luminance`` (4-D: phi_i, theta_i,
rows, columns) and ``spectra`` (5-D: phi_i, theta_i, wavelength, rows, columns),
``jacobian`` (one uint8).

Evaluation (``BRDF::eval`` of the reference loader), which returns f_r cos(theta_o):

    w_m = normalise(w_i + w_o)                  (half vector)
    u_m = (sqrt(2 theta_m / pi), (phi_m - phi_i + pi) / (2 pi) mod 1)   (isotropic files)
    s   = invert(vndf[phi_i, theta_i], u_m)     (marginal-conditional warp of the VNDF)
    f_r cos(theta_o) = spectra[phi_i, theta_i, lambda](s) * ndf(u_m) / (4 sigma(u_i))

with bilinear interpolation of ``spectra`` in ``s`` and linear interpolation
between the incidence-grid slices. Only isotropic files (at most two ``phi_i``
samples) are supported; anisotropic files raise :class:`BsdfError`.

Integration (:func:`directional_hemispherical_reflectance`)
-----------------------------------------------------------
Substituting dw_o = 4 (w_i.w_m) dw_m, dw_m = sin(theta_m) dtheta_m dphi_m,
theta_m = pi u^2 / 2 and phi_m - phi_i = (2 v - 1) pi turns the integral into

    rho(lambda) = integral_0^1 integral_0^1 f_r cos(theta_o) * 8 pi^2 u sin(theta_m) (w_i.w_m) du dv

over the unit square of the file's own parameterization, restricted to half
vectors whose reflected direction is above the horizon (``w_o.z > 0``) and
that face the incident direction (``w_i.w_m > 0``). In this domain the BRDF is
smooth even for a glossy paint: the specular lobe is a broad feature of the
(u, v) square. The integral is evaluated with the midpoint rule on an ``n_u``
by ``n_v`` grid. Because the warp inversion and the bilinear interpolation of
``spectra`` are both linear in the spectra, each grid point's weight is
scattered onto the four corner cells of ``spectra`` once and the spectrum is a
single weighted sum, so the cost does not grow with the number of wavelengths.

A **perfectly specular** (Dirac) component cannot occur: the BRDF is tabulated on
a grid (32 x 32 cells per wavelength and incidence angle in the published files), so
the file holds at most a narrow but finite lobe. That lobe is integrated like any other
and nothing is excluded. Two errors apply, and ``tests/test_rgl_epfl_bsdf.py`` measures
both against independent oracles (a Lambertian BRDF of albedo ``a`` must give ``a``; a
Gaussian lobe in half-vector angle against a one-dimensional quadrature):

* the quadrature error (the midpoint rule), at most about 1e-4 absolute at the default
  grid and reported per call as ``Reflectance.max_abs_difference``;
* the tabulation error, from interpolating the stored grids: about 0.1 % of ``a`` for a
  Lambertian BRDF at a stored incidence angle, 0.3 % between stored angles about 11
  degrees apart, and for a glossy lobe 0.4 %, 0.7 %, 1.7 % and 4.9 % of its reflectance
  at half-vector widths of 11.5, 5.7, 2.9 and 1.1 degrees. A true mirror (a lobe far
  narrower than a cell) is not representable and would have to be added analytically
  as the Fresnel reflectance; none of the paints in the database needs that.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

__all__ = [
    "BsdfError",
    "Reflectance",
    "SpectralBsdf",
    "directional_hemispherical_reflectance",
    "read_bsdf",
    "read_tensor_file",
]

_MAGIC = b"tensor_file\x00"
_MAX_FIELDS = 64
_MAX_NDIM = 8
_MAX_NAME_LENGTH = 256

# dtype code -> (numpy dtype, size in bytes), from powitacq.inl's Tensor::Type.
_DTYPES: dict[int, np.dtype[np.generic]] = {
    1: np.dtype("<u1"),
    2: np.dtype("<i1"),
    3: np.dtype("<u2"),
    4: np.dtype("<i2"),
    5: np.dtype("<u4"),
    6: np.dtype("<i4"),
    7: np.dtype("<u8"),
    8: np.dtype("<i8"),
    9: np.dtype("<f2"),
    10: np.dtype("<f4"),
    11: np.dtype("<f8"),
}

# Largest array accepted from a file (elements); the real files are ~1.7 M.
_MAX_ELEMENTS = 200_000_000


class BsdfError(ValueError):
    """A ``.bsdf`` file is malformed, truncated, or not a supported layout."""


@dataclass(frozen=True)
class SpectralBsdf:
    """The fields of an isotropic spectral BSDF file that evaluation needs.

    Attributes:
        description: The file's free-text description (may be empty).
        theta_i_rad: Incidence polar angles of the tabulation, radians, increasing.
        phi_i_rad: Incidence azimuths of the tabulation, radians.
        wavelengths_nm: Wavelength axis, nm, strictly increasing.
        ndf: Normal distribution function samples, shape (rows, columns).
        sigma: Projected-area samples, shape (rows, columns).
        vndf: VNDF densities, shape (phi_i, theta_i, rows, columns).
        spectra: Spectral samples, shape (phi_i, theta_i, wavelength, rows, columns).
    """

    description: str
    theta_i_rad: NDArray[np.float64]
    phi_i_rad: NDArray[np.float64]
    wavelengths_nm: NDArray[np.float64]
    ndf: NDArray[np.float64]
    sigma: NDArray[np.float64]
    vndf: NDArray[np.float64]
    spectra: NDArray[np.float32]


@dataclass(frozen=True)
class Reflectance:
    """A directional-hemispherical reflectance spectrum with its error estimate.

    Attributes:
        theta_i_deg: Incidence angle used (degrees from the surface normal).
        values: Reflectance per wavelength (fractions), same order as the file's axis.
        max_abs_difference: Largest absolute difference between this result and the
            same integral on a grid with half the points per axis (a convergence
            error estimate; the stated result uses the finer grid).
        n_u: Grid points along the polar half-vector axis.
        n_v: Grid points along the azimuthal axis.
    """

    theta_i_deg: float
    values: NDArray[np.float64]
    max_abs_difference: float
    n_u: int
    n_v: int


def read_tensor_file(path: Path) -> dict[str, NDArray[np.generic]]:
    """Read every field of a ``tensor_file`` container, checking all bounds.

    Args:
        path: The file to read.

    Returns:
        Field name to array (C order, native byte order).

    Raises:
        BsdfError: On a wrong header or version, an unknown dtype, a length, offset
            or size that does not fit the file, or an implausible shape.
    """
    raw = Path(path).read_bytes()
    size = len(raw)
    if size < 18 or raw[:12] != _MAGIC[:12]:
        raise BsdfError(f"{path}: not a tensor_file (bad header)")
    if raw[12:14] != b"\x01\x00":
        raise BsdfError(f"{path}: unsupported tensor_file version {tuple(raw[12:14])}")
    (n_fields,) = struct.unpack_from("<I", raw, 14)
    if n_fields > _MAX_FIELDS:
        raise BsdfError(f"{path}: {n_fields} fields (more than {_MAX_FIELDS})")
    pos = 18
    fields: dict[str, NDArray[np.generic]] = {}
    for _ in range(n_fields):
        if pos + 2 > size:
            raise BsdfError(f"{path}: truncated field table")
        (name_len,) = struct.unpack_from("<H", raw, pos)
        pos += 2
        if name_len > _MAX_NAME_LENGTH or pos + name_len + 2 + 1 + 8 > size:
            raise BsdfError(f"{path}: truncated or oversized field name")
        name = raw[pos : pos + name_len].decode("ascii", errors="replace")
        pos += name_len
        (ndim,) = struct.unpack_from("<H", raw, pos)
        dtype_code = raw[pos + 2]
        (offset,) = struct.unpack_from("<Q", raw, pos + 3)
        pos += 11
        if ndim > _MAX_NDIM or pos + 8 * ndim > size:
            raise BsdfError(f"{path}: field {name!r}: bad rank {ndim}")
        shape = struct.unpack_from(f"<{ndim}Q", raw, pos)
        pos += 8 * ndim
        dtype = _DTYPES.get(dtype_code)
        if dtype is None:
            raise BsdfError(f"{path}: field {name!r}: unknown dtype code {dtype_code}")
        count = math.prod(shape)
        if count > _MAX_ELEMENTS:
            raise BsdfError(f"{path}: field {name!r}: {count} elements is implausible")
        nbytes = count * dtype.itemsize
        if offset > size or offset + nbytes > size:
            raise BsdfError(
                f"{path}: field {name!r}: data [{offset}, {offset + nbytes}) lies outside "
                f"the {size}-byte file"
            )
        array = np.frombuffer(raw, dtype=dtype, count=count, offset=offset).reshape(shape)
        fields[name] = array.astype(dtype.newbyteorder("="), copy=True)
    return fields


def read_bsdf(path: Path) -> SpectralBsdf:
    """Read and validate an isotropic spectral BSDF file.

    Args:
        path: A ``*_spec.bsdf`` file.

    Returns:
        The parsed fields.

    Raises:
        BsdfError: If a required field is missing or has the wrong dtype or shape, the
            wavelength axis is not strictly increasing, or the file is anisotropic.
    """
    f = read_tensor_file(path)

    def need(name: str, ndim: int, dtype_kind: str) -> NDArray[np.generic]:
        arr = f.get(name)
        if arr is None:
            raise BsdfError(f"{path}: missing field {name!r}")
        if arr.ndim != ndim or arr.dtype.kind != dtype_kind:
            raise BsdfError(
                f"{path}: field {name!r} has shape {arr.shape} dtype {arr.dtype}; "
                f"expected {ndim}-D kind {dtype_kind!r}"
            )
        return arr

    theta_i = need("theta_i", 1, "f").astype(np.float64)
    phi_i = need("phi_i", 1, "f").astype(np.float64)
    wavelengths = need("wavelengths", 1, "f").astype(np.float64)
    ndf = need("ndf", 2, "f").astype(np.float64)
    sigma = need("sigma", 2, "f").astype(np.float64)
    vndf = need("vndf", 4, "f").astype(np.float64)
    spectra = need("spectra", 5, "f").astype(np.float32)
    description = bytes(need("description", 1, "u")).decode("utf-8", errors="replace")

    n_phi, n_theta, n_wl = phi_i.size, theta_i.size, wavelengths.size
    if n_phi > 2:
        raise BsdfError(f"{path}: anisotropic BSDF ({n_phi} incidence azimuths) is not supported")
    if n_phi < 1 or n_theta < 1 or n_wl < 2:
        raise BsdfError(f"{path}: empty incidence or wavelength axis")
    if not np.all(np.isfinite(wavelengths)) or np.any(np.diff(wavelengths) <= 0):
        raise BsdfError(f"{path}: wavelengths are not finite and strictly increasing")
    if np.any(np.diff(theta_i) <= 0) or np.any(np.diff(phi_i) <= 0):
        raise BsdfError(f"{path}: incidence angles are not strictly increasing")
    if (
        vndf.shape[:2] != (n_phi, n_theta)
        or spectra.shape[:3] != (n_phi, n_theta, n_wl)
        or spectra.shape[3] != spectra.shape[4]
        or min(vndf.shape[2:]) < 2
        or min(ndf.shape) < 2
        or min(sigma.shape) < 2
        or min(spectra.shape[3:]) < 2
    ):
        raise BsdfError(
            f"{path}: inconsistent shapes: theta_i {theta_i.shape}, phi_i {phi_i.shape}, "
            f"wavelengths {wavelengths.shape}, vndf {vndf.shape}, spectra {spectra.shape}"
        )
    if not (np.all(np.isfinite(vndf)) and np.all(vndf >= 0) and np.all(np.isfinite(ndf))):
        raise BsdfError(f"{path}: vndf must be finite and non-negative, ndf finite")
    return SpectralBsdf(
        description=description,
        theta_i_rad=theta_i,
        phi_i_rad=phi_i,
        wavelengths_nm=wavelengths,
        ndf=ndf,
        sigma=sigma,
        vndf=vndf,
        spectra=spectra,
    )


def _interval_weights(grid: NDArray[np.float64], x: float) -> tuple[int, float]:
    """Return the left index and right weight of linear interpolation in ``grid``.

    Mirrors ``find_interval`` plus the clamped weight of the reference loader.

    Args:
        grid: Increasing parameter values (length 1 means no dependence).
        x: The parameter value.

    Returns:
        ``(index, w1)``: the slice index and the weight of slice ``index + 1``.
    """
    if grid.size == 1:
        return 0, 0.0
    i = int(np.clip(np.searchsorted(grid, x, side="right") - 1, 0, grid.size - 2))
    w1 = float(np.clip((x - grid[i]) / (grid[i + 1] - grid[i]), 0.0, 1.0))
    return i, w1


def _blend(
    arr: NDArray[np.float64], phi: tuple[int, float], theta: tuple[int, float]
) -> NDArray[np.float64]:
    """Linearly blend the (phi_i, theta_i) slices of ``arr`` (first two axes).

    Args:
        arr: Array whose first two axes are the incidence grid.
        phi: ``(index, weight)`` along the first axis.
        theta: ``(index, weight)`` along the second axis.

    Returns:
        The blended array without the first two axes.
    """
    p0, wp = phi
    t0, wt = theta
    n_phi, n_theta = arr.shape[:2]
    p1 = min(p0 + 1, n_phi - 1)
    t1 = min(t0 + 1, n_theta - 1)
    blended: NDArray[np.float64] = (
        (1 - wp) * (1 - wt) * arr[p0, t0]
        + (1 - wp) * wt * arr[p0, t1]
        + wp * (1 - wt) * arr[p1, t0]
        + wp * wt * arr[p1, t1]
    )
    return blended


def _bilinear(
    grid: NDArray[np.float64], x: NDArray[np.float64], y: NDArray[np.float64]
) -> NDArray[np.float64]:
    """Bilinearly interpolate a (rows, cols) grid on the unit square.

    Args:
        grid: Samples, rows along y, columns along x.
        x: Unit-square x coordinates (columns).
        y: Unit-square y coordinates (rows).

    Returns:
        The interpolated values, shaped like ``x``.
    """
    rows, cols = grid.shape
    fx = x * (cols - 1)
    fy = y * (rows - 1)
    ix = np.minimum(fx.astype(np.int64), cols - 2)
    iy = np.minimum(fy.astype(np.int64), rows - 2)
    wx = fx - ix
    wy = fy - iy
    out: NDArray[np.float64] = (1 - wy) * ((1 - wx) * grid[iy, ix] + wx * grid[iy, ix + 1]) + wy * (
        (1 - wx) * grid[iy + 1, ix] + wx * grid[iy + 1, ix + 1]
    )
    return out


def _vndf_cdfs(
    data: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """Build the normalised density and the two CDFs of a ``Marginal2D`` slice.

    Args:
        data: One (rows, cols) VNDF slice.

    Returns:
        ``(density, conditional_cdf, marginal_cdf)`` exactly as the reference
        constructor builds them (trapezoid rule in index units, normalised so the
        marginal CDF ends at 1).
    """
    rows, cols = data.shape
    cond = np.zeros((rows, cols))
    cond[:, 1:] = np.cumsum(0.5 * (data[:, :-1] + data[:, 1:]), axis=1)
    row_totals = cond[:, -1]
    marg = np.zeros(rows)
    marg[1:] = np.cumsum(0.5 * (row_totals[:-1] + row_totals[1:]))
    total = marg[-1]
    if not total > 0:
        raise BsdfError("vndf slice has no mass")
    return data / total, cond / total, marg / total


def _invert_vndf(
    density: NDArray[np.float64],
    cond: NDArray[np.float64],
    marg: NDArray[np.float64],
    ux: NDArray[np.float64],
    uy: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Invert the marginal-conditional warp: half-vector coordinates to samples.

    Port of ``Marginal2D::invert`` (one parameter slice).

    Args:
        density: Normalised density, (rows, cols).
        cond: Conditional CDF, (rows, cols).
        marg: Marginal CDF, (rows,).
        ux: Half-vector polar coordinate u (columns axis), in [0, 1].
        uy: Half-vector azimuth coordinate v (rows axis), in [0, 1].

    Returns:
        ``(sx, sy)``: the warped sample coordinates in the unit square.
    """
    rows, cols = density.shape
    px = ux * (cols - 1)
    py = uy * (rows - 1)
    ix = np.minimum(px.astype(np.int64), cols - 2)
    iy = np.minimum(py.astype(np.int64), rows - 2)
    fx = px - ix
    fy = py - iy
    v00 = density[iy, ix]
    v10 = density[iy, ix + 1]
    v01 = density[iy + 1, ix]
    v11 = density[iy + 1, ix + 1]
    c0 = (1 - fy) * v00 + fy * v01
    c1 = (1 - fy) * v10 + fy * v11
    sx = fx * (c0 + 0.5 * fx * (c1 - c0))
    sx = sx + (1 - fy) * cond[iy, ix] + fy * cond[iy + 1, ix]
    r0 = cond[iy, cols - 1]
    r1 = cond[iy + 1, cols - 1]
    sx = sx / ((1 - fy) * r0 + fy * r1)
    sy = fy * (r0 + 0.5 * fy * (r1 - r0)) + marg[iy]
    return sx, sy


def _integrate_once(
    bsdf: SpectralBsdf, theta_i_rad: float, n_u: int, n_v: int
) -> NDArray[np.float64]:
    """Integrate f_r cos over the outgoing hemisphere on an (n_u, n_v) midpoint grid.

    Args:
        bsdf: The BSDF.
        theta_i_rad: Incidence polar angle in radians (azimuth is taken as 0).
        n_u: Points along u (half-vector polar axis).
        n_v: Points along v (half-vector azimuth axis).

    Returns:
        Reflectance per wavelength (float64).
    """
    phi_i = 0.0
    phi_idx = _interval_weights(bsdf.phi_i_rad, phi_i)
    theta_idx = _interval_weights(bsdf.theta_i_rad, theta_i_rad)
    density, cond, marg = _vndf_cdfs(_blend(bsdf.vndf, phi_idx, theta_idx))
    slices = _blend(bsdf.spectra.astype(np.float64), phi_idx, theta_idx)  # (wl, rows, cols)
    n_wl, rows, cols = slices.shape

    wi = np.array([math.sin(theta_i_rad), 0.0, math.cos(theta_i_rad)])
    u_i = math.sqrt(theta_i_rad * 2.0 / math.pi)
    v_i = (phi_i + math.pi) / (2.0 * math.pi)
    sigma_i = float(_bilinear(bsdf.sigma, np.array([u_i]), np.array([v_i]))[0])
    if not sigma_i > 0:
        raise BsdfError("projected area sigma is not positive at the incidence angle")

    weights = np.zeros(rows * cols)
    chunk = max(1, 1_000_000 // n_v)
    v = (np.arange(n_v) + 0.5) / n_v
    for start in range(0, n_u, chunk):
        stop = min(n_u, start + chunk)
        u = (np.arange(start, stop) + 0.5) / n_u
        ug, vg = np.meshgrid(u, v, indexing="ij")
        theta_m = ug**2 * (math.pi / 2.0)
        phi_m = phi_i + (2.0 * vg - 1.0) * math.pi
        sin_m = np.sin(theta_m)
        wm = np.stack([np.cos(phi_m) * sin_m, np.sin(phi_m) * sin_m, np.cos(theta_m)], axis=-1)
        wi_dot_wm = wm @ wi
        wo_z = 2.0 * wi_dot_wm * wm[..., 2] - wi[2]
        visible = (wi_dot_wm > 0.0) & (wo_z > 0.0)
        sx, sy = _invert_vndf(density, cond, marg, ug, vg)
        sx = np.clip(sx, 0.0, 1.0)
        sy = np.clip(sy, 0.0, 1.0)
        # f_r cos = spectra(s) * ndf(u_m) / (4 sigma(u_i)); dw_o = 4 (wi.wm) dw_m
        ndf = _bilinear(bsdf.ndf, ug, vg)
        jac = 8.0 * math.pi**2 * ug * sin_m * wi_dot_wm
        w = np.where(visible, ndf * jac / (4.0 * sigma_i), 0.0) / (n_u * n_v)
        # scatter the weight onto the four corner cells of the spectra grid
        fx = sx * (cols - 1)
        fy = sy * (rows - 1)
        ix = np.minimum(fx.astype(np.int64), cols - 2)
        iy = np.minimum(fy.astype(np.int64), rows - 2)
        wx = fx - ix
        wy = fy - iy
        for dy, dx, wc in (
            (0, 0, (1 - wy) * (1 - wx)),
            (0, 1, (1 - wy) * wx),
            (1, 0, wy * (1 - wx)),
            (1, 1, wy * wx),
        ):
            idx = ((iy + dy) * cols + (ix + dx)).ravel()
            weights += np.bincount(idx, weights=(w * wc).ravel(), minlength=rows * cols)
    spectrum: NDArray[np.float64] = slices.reshape(n_wl, rows * cols) @ weights
    return spectrum


def directional_hemispherical_reflectance(
    bsdf: SpectralBsdf, theta_i_deg: float, *, n_u: int = 512, n_v: int = 1024
) -> Reflectance:
    """Directional-hemispherical reflectance of a spectral BSDF at one incidence angle.

    Computes ``rho(lambda) = integral f_r cos(theta_o) dw_o`` over the outgoing
    hemisphere (dimensionless fraction; see the module docstring for the change of
    variables and the evaluation model). Valid for incidence angles within the
    file's ``theta_i`` grid (0 to about 90 degrees for the published files; outside
    the grid the nearest slice is used). The integral is a midpoint rule on an
    ``n_u`` by ``n_v`` grid; the returned ``max_abs_difference`` compares it with the
    same rule on a grid with half the points per axis.

    Args:
        bsdf: A parsed isotropic BSDF.
        theta_i_deg: Incidence polar angle from the surface normal, degrees, 0 to <90.
        n_u: Grid points along the polar half-vector axis (>= 8).
        n_v: Grid points along the azimuth half-vector axis (>= 8).

    Returns:
        The reflectance spectrum and its convergence error estimate.

    Raises:
        BsdfError: If ``theta_i_deg`` is outside [0, 90) or the grid is too small.
    """
    if not 0.0 <= theta_i_deg < 90.0:
        raise BsdfError(f"theta_i_deg must be in [0, 90), got {theta_i_deg}")
    if n_u < 8 or n_v < 8:
        raise BsdfError("n_u and n_v must be at least 8")
    theta_i_rad = math.radians(theta_i_deg)
    fine = _integrate_once(bsdf, theta_i_rad, n_u, n_v)
    coarse = _integrate_once(bsdf, theta_i_rad, max(8, n_u // 2), max(8, n_v // 2))
    return Reflectance(
        theta_i_deg=theta_i_deg,
        values=fine,
        max_abs_difference=float(np.max(np.abs(fine - coarse))),
        n_u=n_u,
        n_v=n_v,
    )
