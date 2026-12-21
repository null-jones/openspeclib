"""Synthetic spectral BSDF files in the RGL-EPFL ``tensor_file`` layout, for tests.

``make_bsdf`` writes a file whose BRDF is an analytic function chosen by the test, so the
reader and the hemispherical integration can be checked against a known answer. Nothing
here is RGL-EPFL data. The warp from half-vector coordinates to the unit square is built
here with plain numerical integration of the bilinear VNDF density (the *definition* of
the marginal-conditional warp), not with the code under test.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Callable
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

# g(wi, wo, wavelength_index) -> f_r cos(theta_o); wi (3,), wo (N, 3)
BrdfCos = Callable[[NDArray[np.float64], NDArray[np.float64], int], NDArray[np.float64]]
# density(theta_m, phi_rel, theta_i_rad) -> positive VNDF density samples on the (u, v) grid
Density = Callable[[NDArray[np.float64], NDArray[np.float64], float], NDArray[np.float64]]

_DTYPE_CODES = {np.dtype("uint8"): 1, np.dtype("uint32"): 5, np.dtype("float32"): 10}


def write_tensor_file(path: Path, fields: dict[str, NDArray[np.generic]]) -> None:
    """Write ``fields`` as a ``tensor_file`` 1.0 container (little-endian).

    Args:
        path: Output file.
        fields: Field name to array (uint8 or float32).
    """
    table = bytearray()
    entries = []
    for name, arr in fields.items():
        entries.append((name, np.ascontiguousarray(arr)))
    header_size = 12 + 2 + 4
    for name, arr in entries:
        header_size += 2 + len(name) + 2 + 1 + 8 + 8 * arr.ndim
    offset = header_size
    blobs = []
    for name, arr in entries:
        table += struct.pack("<H", len(name)) + name.encode("ascii")
        table += struct.pack("<HBQ", arr.ndim, _DTYPE_CODES[arr.dtype], offset)
        table += struct.pack(f"<{arr.ndim}Q", *arr.shape)
        blob = arr.astype(arr.dtype.newbyteorder("<")).tobytes()
        blobs.append(blob)
        offset += len(blob)
    out = b"tensor_file\x00" + b"\x01\x00" + struct.pack("<I", len(entries)) + bytes(table)
    path.write_bytes(out + b"".join(blobs))


def _warp_u_for_samples(
    density: NDArray[np.float64], n_samples: int
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Half-vector coordinates (u, v) of the cells of an ``n_samples`` square sample grid.

    Defines the warp as the marginal-conditional inverse-CDF map of the bilinear density
    (trapezoid integration on a fine grid): ``s_y = CDF of the row marginal at v`` and
    ``s_x = conditional CDF at u``. Returns where each grid cell ``s = (c, r) / (n - 1)``
    lands.

    Args:
        density: (rows, cols) density table.
        n_samples: Cells per axis of the spectra grid.

    Returns:
        ``(u, v)`` arrays of shape (n_samples, n_samples) indexed [row, column].
    """
    rows, cols = density.shape
    fine = 2001
    uu = np.linspace(0.0, 1.0, fine)
    vv = np.linspace(0.0, 1.0, fine)
    # bilinear density on the fine grid
    fx = uu * (cols - 1)
    fy = vv * (rows - 1)
    ix = np.minimum(fx.astype(int), cols - 2)
    iy = np.minimum(fy.astype(int), rows - 2)
    wx = fx - ix
    wy = fy - iy
    p = (1 - wy)[:, None] * ((1 - wx) * density[iy][:, ix] + wx * density[iy][:, ix + 1]) + wy[
        :, None
    ] * ((1 - wx) * density[iy + 1][:, ix] + wx * density[iy + 1][:, ix + 1])
    du = uu[1] - uu[0]
    cond_cdf = np.concatenate(
        [np.zeros((fine, 1)), np.cumsum(0.5 * (p[:, 1:] + p[:, :-1]) * du, axis=1)], axis=1
    )
    marginal = cond_cdf[:, -1]
    marg_cdf = np.concatenate([[0.0], np.cumsum(0.5 * (marginal[1:] + marginal[:-1]) * du)])
    marg_cdf /= marg_cdf[-1]
    s = np.arange(n_samples) / (n_samples - 1)
    v_of_sy = np.interp(s, marg_cdf, vv)  # (n_samples,) for each row r
    u_out = np.zeros((n_samples, n_samples))
    for r, v in enumerate(v_of_sy):
        i = min(int(np.searchsorted(vv, v)), fine - 1)
        # conditional CDF at v by linear blend of the neighbouring fine rows
        i0 = max(i - 1, 0)
        t = 0.0 if i == i0 else (v - vv[i0]) / (vv[i] - vv[i0])
        row = (1 - t) * cond_cdf[i0] + t * cond_cdf[i]
        row = row / row[-1]
        u_out[r] = np.interp(s, row, uu)
    v_out = np.repeat(v_of_sy[:, None], n_samples, axis=1)
    return u_out, v_out


def make_bsdf(
    path: Path,
    brdf_cos: BrdfCos,
    density: Density,
    *,
    theta_i_deg: tuple[float, ...] = (0.0, 30.0, 60.0, 89.99),
    wavelengths_nm: tuple[float, ...] = (450.0, 550.0, 650.0),
    n_spectra_grid: int = 33,
    n_vndf_grid: int = 65,
    description: str = "synthetic test BSDF",
) -> None:
    """Write a synthetic isotropic spectral BSDF whose f_r cos is ``brdf_cos``.

    The stored ``spectra`` satisfy ``f_r cos = spectra(s) * ndf(u) / (4 sigma(u_i))`` at
    the cell centres of the warp built from ``density``, which is the model the reader
    assumes; ``ndf`` and ``sigma`` are arbitrary positive tables (they cancel).

    Args:
        path: Output file.
        brdf_cos: ``f_r cos(theta_o)`` as a function of ``wi``, ``wo`` and wavelength index.
        density: Positive VNDF density as a function of ``(theta_m, phi_rel, theta_i_rad)``.
        theta_i_deg: Incidence grid, degrees.
        wavelengths_nm: Wavelength axis.
        n_spectra_grid: Cells per axis of the ``spectra`` grid.
        n_vndf_grid: Samples per axis of the ``vndf`` table.
        description: Free-text description stored in the file.
    """
    theta_i = np.radians(np.array(theta_i_deg))
    uu = np.linspace(0.0, 1.0, n_vndf_grid)
    ug, vg = np.meshgrid(uu, uu)  # [row=v, col=u]
    theta_m_tab = ug**2 * (math.pi / 2)
    phi_rel_tab = (2 * vg - 1) * math.pi
    n_u_tab = 64
    ndf_tab = np.tile(1.0 + np.linspace(0, 1, n_u_tab)[None, :], (2, 1))
    sigma_tab = np.tile(0.8 + 0.2 * np.linspace(0, 1, n_u_tab)[None, :], (2, 1))

    def tab(arr: NDArray[np.float64], u: NDArray[np.float64]) -> NDArray[np.float64]:
        return np.interp(u, np.linspace(0, 1, arr.shape[1]), arr[0])

    vndf = np.zeros((1, len(theta_i), n_vndf_grid, n_vndf_grid))
    spectra = np.zeros((1, len(theta_i), len(wavelengths_nm), n_spectra_grid, n_spectra_grid))
    for t, th in enumerate(theta_i):
        dens = density(theta_m_tab, phi_rel_tab, float(th))
        assert np.all(dens > 0)
        vndf[0, t] = dens
        u_cells, v_cells = _warp_u_for_samples(dens, n_spectra_grid)
        theta_m = u_cells**2 * (math.pi / 2)
        phi_m = (2 * v_cells - 1) * math.pi  # phi_i = 0
        wm = np.stack(
            [np.cos(phi_m) * np.sin(theta_m), np.sin(phi_m) * np.sin(theta_m), np.cos(theta_m)],
            axis=-1,
        ).reshape(-1, 3)
        wi = np.array([math.sin(th), 0.0, math.cos(th)])
        wo = 2.0 * (wm @ wi)[:, None] * wm - wi
        sigma_i = tab(sigma_tab, np.array([math.sqrt(th * 2 / math.pi)]))[0]
        ndf_m = tab(ndf_tab, u_cells.ravel())
        for w in range(len(wavelengths_nm)):
            g = brdf_cos(wi, wo, w)
            spectra[0, t, w] = (g * 4.0 * sigma_i / ndf_m).reshape(n_spectra_grid, n_spectra_grid)

    desc = np.frombuffer(description.encode(), dtype=np.uint8)
    write_tensor_file(
        path,
        {
            "version": np.array([1, 0], dtype=np.uint32),
            "description": desc,
            "phi_i": np.array([0.0], dtype=np.float32),
            "theta_i": theta_i.astype(np.float32),
            "wavelengths": np.array(wavelengths_nm, dtype=np.float32),
            "sigma": sigma_tab.astype(np.float32),
            "ndf": ndf_tab.astype(np.float32),
            "vndf": vndf.astype(np.float32),
            "luminance": np.ones((1, len(theta_i), 32, 32), dtype=np.float32),
            "spectra": spectra.astype(np.float32),
            "jacobian": np.array([1], dtype=np.uint8),
            "valid": np.ones(1024, dtype=np.uint8),
        },
    )
