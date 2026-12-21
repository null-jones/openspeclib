"""Tests for the boreal leaf and needle loader, with synthetic files (no network)."""

import datetime as dt
import hashlib
import io
import math
import urllib.error
import zipfile
from pathlib import Path

import pytest

from openspeclib.loaders import hovi_boreal_leaves as hovi
from openspeclib.models import Geometry, Quantity

N = len(hovi.SPECTRUM_HEADER)
SAMPLES = [
    "16-May-2016,BETPEN,1,TOP,c0,1",
    "22-Jul-2016,PICABI,2,BOTTOM,c1,3",
    "09-Aug-2016,LARLAR,1,TOP,c0,2",
    "01-Aug-2016,PINSYL,3,TOP,c1,1",
]


def _spectrum(value: float, broadleaf: bool = False) -> list[float]:
    """A flat spectrum, with the broadleaf NaN edges (below 400, above 2300 nm)."""
    out = [value] * N
    if broadleaf:
        out[:50] = [float("nan")] * 50
        out[-200:] = [float("nan")] * 200
    return out


def _rows(side: str, quantity: str) -> list[list[float]]:
    base = {"reflectance": 0.4, "transmittance": 0.3}[quantity] + (0.01 if side == "B" else 0)
    rows = [_spectrum(base, broadleaf=True)]
    rows.append([float("nan")] * N if side == "B" else _spectrum(base + 0.02))
    rows.append(_spectrum(base + 0.03))
    needle = _spectrum(base + 0.04)
    if quantity == "transmittance":
        needle[100] = -0.05
    rows.append(needle)
    return rows


def _write(directory: Path, samples: list[str] = SAMPLES, edit=None) -> Path:  # type: ignore[no-untyped-def]
    directory.mkdir(parents=True, exist_ok=True)
    (directory / hovi.SAMPLE_LIST).write_text(
        "\n".join([",".join(hovi.SAMPLE_HEADER), *samples]) + "\n", encoding="utf-8"
    )
    for side in hovi.SIDES:
        for quantity in hovi.QUANTITIES:
            rows = _rows(side, quantity.value)
            if edit:
                edit(side, quantity.value, rows)
            text = [",".join(hovi.SPECTRUM_HEADER)]
            text += [",".join(f"{v:.6f}" for v in r) for r in rows]
            (directory / hovi.spectrum_file(quantity, side)).write_text(
                "\n".join(text) + "\n", encoding="utf-8"
            )
    return directory


def _load(directory: Path):  # type: ignore[no-untyped-def]
    loader = hovi.HoviBorealLeavesLoader()
    return list(loader.load(directory)), loader.fatal_error_count


def test_records_pairs_and_metadata(tmp_path: Path) -> None:
    records, errors = _load(_write(tmp_path))
    assert errors == 0
    # Four samples, two sides, two quantities, less the two spruce side B spectra.
    assert len(records) == 14
    by_id = {r.id: r for r in records}
    assert len(by_id) == 14
    for r in records:
        partner = by_id[r.extra["paired_spectrum_id"]]
        assert partner.extra["paired_spectrum_id"] == r.id
        assert partner.sample.id == r.sample.id
        assert partner.extra["side"] == r.extra["side"]
        assert partner.measurement.quantity != r.measurement.quantity
        assert r.measurement.geometry == Geometry.DIRECTIONAL_HEMISPHERICAL
        assert r.license == "CC-BY-4.0"
        assert r.extra["source_reflectance_divisor"] == 1
        assert r.spectral_data.wavelengths[0] == 350
        assert r.spectral_data.wavelengths[-1] == 2500
        assert len(r.spectral_data.values) == 2151


def test_broadleaf_values_names_and_nan_edges(tmp_path: Path) -> None:
    records, _ = _load(_write(tmp_path))
    r = records[0]
    assert r.id == "hovi_boreal_leaves:BETPEN_2016-05-16_t1_TOP_c0_s1_A_reflectance"
    assert r.material.name == "Betula pendula (silver birch) leaf"
    assert r.material.subcategory == "leaf"
    assert r.measurement.date == dt.date(2016, 5, 16)
    assert "double" in (r.measurement.instrument or "")
    assert "gap_fraction_corrected" not in r.measurement.processing
    assert r.spectral_data.values[50] == pytest.approx(0.4, rel=1e-9, abs=0)
    assert all(math.isnan(v) for v in r.spectral_data.values[:50])
    assert all(math.isnan(v) for v in r.spectral_data.values[-200:])
    assert r.extra["side_anatomy"] == "adaxial"
    assert records[2].extra["side_anatomy"] == "abaxial"
    assert records[1].measurement.quantity == Quantity.TRANSMITTANCE


def test_needle_notes_negatives_and_sides(tmp_path: Path) -> None:
    records, _ = _load(_write(tmp_path))
    spruce = [r for r in records if r.extra["species_code"] == "PICABI"]
    assert [r.extra["side"] for r in spruce] == ["A", "A"]
    assert spruce[0].extra["side_anatomy"] == "not_defined"
    assert any("needle carriers" in n for n in spruce[0].extra["quality_notes"])
    assert spruce[0].extra["age_cohort"] == "c1"
    assert "gap_fraction_corrected" in spruce[0].measurement.processing
    assert "RTS-3ZC" in (spruce[0].measurement.instrument or "")
    larch = [r for r in records if r.extra["species_code"] == "LARLAR"]
    assert {r.extra["side_anatomy"] for r in larch} == {"unreliable"}
    pine_t = [
        r
        for r in records
        if r.extra["species_code"] == "PINSYL" and r.measurement.quantity == Quantity.TRANSMITTANCE
    ]
    # Negative values are kept as published and counted.
    assert pine_t[0].spectral_data.values[100] == pytest.approx(-0.05)
    assert pine_t[0].extra["negative_value_band_count"] == 1
    assert any("needle carriers" in n for n in pine_t[0].extra["quality_notes"])


@pytest.mark.parametrize(
    ("date", "flagged"),
    [("21-Jul-2016", False), ("22-Jul-2016", True), ("01-Aug-2016", True), ("02-Aug-2016", False)],
)
def test_carrier_date_range_is_inclusive(date: str, flagged: bool) -> None:
    sample = hovi.SampleRow(1, hovi._parse_date(date), "PINSYL", 1, "TOP", "c0", 1)
    assert bool(hovi.quality_notes(sample)) is flagged


def test_variety_is_named() -> None:
    sample = hovi.SampleRow(1, dt.date(2016, 7, 5), "PICGLAA", 1, "TOP", "c0", 1)
    assert any("albertiana" in n for n in hovi.quality_notes(sample))
    assert hovi.SPECIES["PICGLAA"].scientific_name == "Picea glauca var. albertiana"


@pytest.mark.parametrize(
    "bad_row",
    [
        "16-May-2016,NOSUCH,1,TOP,c0,1",
        "2016-05-16,BETPEN,1,TOP,c0,1",
        "16-May-2016,BETPEN,1,MIDDLE,c0,1",
        "16-May-2016,BETPEN,1,TOP,c2,1",
        "16-May-2016,BETPEN,1,TOP,c0",
    ],
)
def test_bad_sample_list_is_fatal(tmp_path: Path, bad_row: str) -> None:
    records, errors = _load(_write(tmp_path, samples=[bad_row, *SAMPLES[1:]]))
    assert records == [] and errors == 1


def test_duplicate_sample_is_fatal(tmp_path: Path) -> None:
    records, errors = _load(_write(tmp_path, samples=[SAMPLES[0], *SAMPLES[1:3], SAMPLES[0]]))
    assert records == [] and errors == 1


def test_missing_file_is_fatal(tmp_path: Path) -> None:
    directory = _write(tmp_path)
    (directory / hovi.spectrum_file(Quantity.TRANSMITTANCE, "B")).unlink()
    assert _load(directory) == ([], 1)


@pytest.mark.parametrize("change", ["extra_row", "short_file"])
def test_row_count_must_match(tmp_path: Path, change: str) -> None:
    def edit(side: str, quantity: str, rows: list[list[float]]) -> None:
        if side == "A" and quantity == "reflectance":
            rows.append(rows[0]) if change == "extra_row" else rows.pop()

    _, errors = _load(_write(tmp_path, edit=edit))
    assert errors == 1


def test_percent_values_drop_the_whole_pair(tmp_path: Path) -> None:
    def edit(side: str, quantity: str, rows: list[list[float]]) -> None:
        if side == "A" and quantity == "transmittance":
            rows[2] = _spectrum(30.0)

    records, errors = _load(_write(tmp_path, edit=edit))
    assert errors == 1
    assert len(records) == 12
    ids = {r.id for r in records}
    assert all(r.extra["paired_spectrum_id"] in ids for r in records)


def test_spruce_side_b_data_is_fatal(tmp_path: Path) -> None:
    def edit(side: str, quantity: str, rows: list[list[float]]) -> None:
        if side == "B" and quantity == "reflectance":
            rows[1] = _spectrum(0.4)

    records, errors = _load(_write(tmp_path, edit=edit))
    assert errors == 1 and len(records) == 14


def test_missing_spectrum_outside_spruce_is_fatal(tmp_path: Path) -> None:
    def edit(side: str, quantity: str, rows: list[list[float]]) -> None:
        if side == "B":
            rows[0] = [float("nan")] * N

    _, errors = _load(_write(tmp_path, edit=edit))
    assert errors == 1


@pytest.mark.parametrize("content", ["wl1,wl2\n", ",".join(hovi.SPECTRUM_HEADER) + "\nx,y\n"])
def test_malformed_spectrum_file_is_fatal(tmp_path: Path, content: str) -> None:
    directory = _write(tmp_path)
    (directory / hovi.spectrum_file(Quantity.REFLECTANCE, "A")).write_text(content)
    assert _load(directory) == ([], 1)


def _archive(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, data in files.items():
            z.writestr(hovi.ZIP_FOLDER + name, data)
    return buffer.getvalue()


def test_download_extracts_only_pinned_files(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    pinned = {"sample_list.csv": hashlib.sha256(b"data").hexdigest()}
    monkeypatch.setattr(hovi, "PINNED_SHA256", pinned)
    payload = _archive({"sample_list.csv": b"data", "README.pdf": b"not wanted"})
    calls = []

    def fake(request, timeout):  # type: ignore[no-untyped-def]
        calls.append(request.full_url)
        return io.BytesIO(payload)

    monkeypatch.setattr("urllib.request.urlopen", fake)
    loader = hovi.HoviBorealLeavesLoader()
    loader.download(tmp_path)
    loader.download(tmp_path)  # second call is satisfied by the verified files
    assert calls == [hovi.ZIP_URL]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sample_list.csv"]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"not a zip", "not a zip"),
        (_archive({}), "has no"),
        (_archive({"sample_list.csv": b"tampered"}), "SHA-256"),
    ],
)
def test_download_rejects_bad_archives(tmp_path: Path, monkeypatch, payload, message) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(hovi, "PINNED_SHA256", {"sample_list.csv": "0" * 64})
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(payload))
    with pytest.raises(RuntimeError, match=message):
        hovi.HoviBorealLeavesLoader().download(tmp_path)


@pytest.mark.parametrize(
    "error",
    [urllib.error.HTTPError(hovi.ZIP_URL, 403, "Forbidden", None, None), OSError("down")],  # type: ignore[arg-type]
)
def test_download_network_errors(tmp_path: Path, monkeypatch, error: Exception) -> None:  # type: ignore[no-untyped-def]
    def fake(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise error

    monkeypatch.setattr("urllib.request.urlopen", fake)
    with pytest.raises(RuntimeError, match="failed"):
        hovi.HoviBorealLeavesLoader().download(tmp_path)


def test_cli_registers_the_loader() -> None:
    from openspeclib.cli import LOADERS

    assert hovi.COLLECTION_ID in LOADERS
    assert hovi.HoviBorealLeavesLoader().source_name() == hovi.COLLECTION_ID
    assert hovi.HoviBorealLeavesLoader().collection_info().license == "CC-BY-4.0"
