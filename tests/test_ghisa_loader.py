"""Tests for the GHISA (Global Hyperspectral Imaging Spectral-library of Agricultural crops) loader.

The CONUS product is a CSV fixture (``tests/fixtures/ghisa``). The three
``.xlsx`` products are written by the builders below, which mirror the real
workbooks' layouts: preamble rows, the CASIA Hyperion band-number header,
the transposed ASD sheets (one spectrum per column, metadata rows above a
``band`` row, a headerless broken column, an empty headed column, the
``Corrected Plot ID`` row, UTM coordinates in the 2007 sheets) and the DESIS
sheet with percent values overcorrected below zero at 403 nm.
"""

import hashlib
import math
import re
import shutil
import urllib.request
from pathlib import Path

import openpyxl
import pytest

from openspeclib.loaders import ghisa
from openspeclib.loaders.ghisa import (
    GHISA_FILES,
    GHISA_LICENSE,
    GHISA_SHA256,
    HYPERION_BAND_CENTRES_NM,
    GhisaChecksumError,
    GhisaLoader,
    clean_values,
)
from openspeclib.models import Geometry, Inclusion, MaterialCategory, Quantity, WavelengthUnit
from openspeclib.storage import read_footer, write_collection

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "ghisa"

GHISA_TITLE = "Global Hyperspectral Imaging Spectral-library of Agricultural Crops (GHISA)"
README_LINE = (
    "Important instructions: Please read the readme document with file name: "
    "GHISA-CENTRAL ASIA-UZBEKISTAN-EO-1-Hyperion-ASD-Spectroradiometer-readme"
)


def _write(path: Path, sheets: dict[str, list[list]]) -> None:
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets.items():
        sheet = workbook.create_sheet(title)
        for row in rows:
            sheet.append(row)
    workbook.save(path)


def hyperion_sheet(day: str, bands: list, plots: list[list]) -> list[list]:
    return [
        [GHISA_TITLE],
        ["Hyperspectral library of agricultural crops: Cotton, Maize, and Wheat "],
        ["Country: Uzbekistan, Central Asia"],
        ["Instrument: EO-1 Hyperion"],
        [README_LINE],
        [],
        [f"Hyperion {day} 2007", None, "band", *bands],
        ["Study Area", "Crop", "Plot ID", *["Reflectance"] * len(bands)],
        *plots,
    ]


def write_casia_hyperion(path: Path, bands: list | None = None) -> None:
    bands = bands or [8, 9, 57, 79, 133, 219, 220]
    _write(
        path,
        {
            "Hyperion_29May": hyperion_sheet(
                "29May",
                bands,
                [
                    ["Galaba", "Cotton", 647, 19.10, 18.14, 45.0, 46.0, 30.2, 22.35, 17.91],
                    ["U.Yusupova", "Wheat", 738, 17.11, 16.20, 40.1, 41.3, 28.0, 22.99, 18.07],
                ],
            ),
            "Hyperion_01Aug": hyperion_sheet(
                "01Aug",
                bands,
                [
                    ["Galaba", "Cotton", 647, 14.48, 12.83, 50.2, 49.9, 20.1, 0, 0],
                    ["U.Yusupova", "Wheat", 738, 16.06, 15.26, 35.5, 36.1, 22.0, 11.63, 12.03],
                ],
            ),
        },
    )


def asd_preamble(area: str, year: int, crop: str) -> list[list]:
    return [
        [GHISA_TITLE],
        ["Hyperspectral library of agricultural crops: Cotton, Maize, Wheat, and Alfalfa "],
        ["Country: Uzbekistan, Central Asia"],
        ["Instrument: ASD Spectroradiometer"],
        [f"Study area: {area}"],
        [f"Year: {year}"],
        [README_LINE],
        ["Spectroradiometer"],
        [crop],
    ]


ASD_WAVELENGTHS = [351, 401, 701, 1001, 1381, 1881, 2491]


def write_casia_asd(path: Path) -> None:
    cotton = asd_preamble("Galaba farm", 2006, "Cotton") + [
        ["Lat", None, None, "40.39653", 40.39616, None, 40.4],
        ["Long", None, None, "68.82559", 68.82518, None, 68.8],
        ["Julian Day", None, 126, 127, 146, None, 150, 151],
        ["Plot ID", None, "C1A", "C1A", "C1B", None, "C2A", "C2B"],
        # Column G has values but no "Reflectance" header (excluded); column H
        # has a header but no values (ignored).
        [None, "band", "Reflectance", "Reflectance", "Reflectance", None, None, "Reflectance"],
    ]
    columns = [
        [0.0725, 0.0993, 0.0400, 0.4500, 0.0, 25.4799, 1.2363],
        [0.0588, 0.0800, 0.0350, 0.3900, 0.1880, 0.3300, 0.2200],
        [0.0510, 0.0706, 0.0300, 0.4100, 0.1500, 0.1400, 0.0800],
        None,
        [0.0, 0.0, 0.0, 0.1758, 0.3654, 3.1853, 1.0197],
        None,
    ]
    for i, wavelength in enumerate(ASD_WAVELENGTHS):
        cotton.append([None, wavelength, *[c[i] if c else None for c in columns]])
    wheat = asd_preamble("Galaba & Kuva farm", 2007, "Wheat")[:-1] + [
        ["Lat", None, 4471918],
        ["Long", None, 487286],
        ["Wheat"],
        ["Julian Day", None, 156],
        ["Plot ID", None, "GW1B"],
        [None, "band", "Reflectance"],
    ]
    for i, wavelength in enumerate(ASD_WAVELENGTHS):
        wheat.append([None, wavelength, [0.04, 0.05, 0.03, 0.5, 0.2, 0.3, 0.25][i]])
    alfalfa = asd_preamble("Kuva farm", 2006, "Alfalfa")[:-1] + [
        ["Note: On Dec 2021 I.Mariotto corrected Plot ID for a few samples."],
        ["Spectroradiometer"],
        ["Alfalfa"],
        ["Lat", None, "40.58150"],
        ["Long", None, "72.06985"],
        ["Julian Day", None, 166],
        ["Plot ID", None, "A2A"],
        ["Corrected Plot ID", None, "A3A"],
        [None, "band", "Reflectance"],
    ]
    for i, wavelength in enumerate(ASD_WAVELENGTHS):
        alfalfa.append([None, wavelength, [0.02, 0.03, 0.02, 0.6, 0.3, 0.2, 0.1][i]])
    _write(
        path,
        {
            "Cotton_Reflectance_Galaba_2006": cotton,
            "Wheat_Reflectance_Gal&Kuv_2007": wheat,
            "Alfalfa_Reflectance_Kuva_2006": alfalfa,
        },
    )


def write_desis(path: Path, extra_class: str | None = None) -> None:
    rows = [
        ["DESIS hyperspectral library of agricultural crops "],
        ["Hyperspectral library of agricultural crops: cotton, grapes, hay, tomatoes, ..."],
        ["Country: United States of America"],
        ["Instrument: DESIS 4-bin product"],
        ["Important instructions:"],
        [],
        ["Unique_id", "Sensor", "Year", "Month", 403, 410, 421, 800, 1000, "class", "long", "lat"],
        [1, "desis_4bin", 2021, "August", 5.1, 5.46, 5.27, 45.3, 47.37, "cotton", -120.70, 37.07],
        [140, "desis_4bin", 2021, "August", -47.14, -28.77, 6.25, 38.6, 38.21, "tomatoes", -120.0,
         36.41],  # fmt: skip
        [342, "desis_4bin", 2022, "August", 11.08, 11.89, 12.55, 24.5, 25.08, "fallow", -120.2,
         36.54],  # fmt: skip
        [400, "desis_4bin", 2023, "August", 8, 9, 10, 30, 31, "other", -119.9, 36.3],
    ]
    if extra_class:
        rows.append([401, "desis_4bin", 2023, "August", 8, 9, 10, 30, 31, extra_class, -1, 36])
    _write(path, {"desis_cacv": rows})


@pytest.fixture
def ghisa_dir(tmp_path: Path) -> Path:
    shutil.copy(FIXTURE_DIR / GHISA_FILES["GHISACONUS"], tmp_path)
    write_casia_hyperion(tmp_path / GHISA_FILES["GHISACASIA_Hyperion"])
    write_casia_asd(tmp_path / GHISA_FILES["GHISACASIA_Spectroradiometer"])
    write_desis(tmp_path / GHISA_FILES["GHISACCVDESIS"])
    return tmp_path


@pytest.fixture
def pinned_to_fixtures(ghisa_dir: Path, monkeypatch) -> Path:
    """Pin the checksums to the fixture files, so ``download`` accepts them."""
    hashes = {
        dataset_id: hashlib.sha256((ghisa_dir / name).read_bytes()).hexdigest()
        for dataset_id, name in GHISA_FILES.items()
    }
    monkeypatch.setattr(ghisa, "GHISA_SHA256", hashes)
    return ghisa_dir


def load(path: Path) -> tuple[GhisaLoader, dict[str, object]]:
    loader = GhisaLoader()
    records = {r.id: r for r in loader.load(path)}
    return loader, records


class TestLoadAll:
    def test_counts_ids_and_datasets(self, ghisa_dir):
        loader, records = load(ghisa_dir)
        assert loader.fatal_error_count == 0
        assert sorted(records) == [
            "ghisa:GHISACASIA_Hyperion_2007-05-29_647",
            "ghisa:GHISACASIA_Hyperion_2007-05-29_738",
            "ghisa:GHISACASIA_Hyperion_2007-08-01_647",
            "ghisa:GHISACASIA_Hyperion_2007-08-01_738",
            "ghisa:GHISACASIA_Spectroradiometer_Alfalfa_Reflectance_Kuva_2006_A2A_166",
            "ghisa:GHISACASIA_Spectroradiometer_Cotton_Reflectance_Galaba_2006_C1A_126",
            "ghisa:GHISACASIA_Spectroradiometer_Cotton_Reflectance_Galaba_2006_C1A_127",
            "ghisa:GHISACASIA_Spectroradiometer_Cotton_Reflectance_Galaba_2006_C1B_146",
            "ghisa:GHISACASIA_Spectroradiometer_Wheat_Reflectance_Gal_Kuv_2007_GW1B_156",
            "ghisa:GHISACCVDESIS_1",
            "ghisa:GHISACCVDESIS_140",
            "ghisa:GHISACCVDESIS_342",
            "ghisa:GHISACCVDESIS_400",
            "ghisa:GHISACONUS_1466",
            "ghisa:GHISACONUS_2001",
            "ghisa:GHISACONUS_3005",
        ]
        for record in records.values():
            assert record.collection == "ghisa"
            assert record.license == GHISA_LICENSE
            assert record.measurement.quantity == Quantity.REFLECTANCE
            assert record.spectral_data.wavelength_unit == WavelengthUnit.NANOMETERS
        datasets = loader.datasets()
        assert {k: (d.spectra_available, d.spectra_included) for k, d in datasets.items()} == {
            "GHISACONUS": (3, 3),
            "GHISACASIA_Hyperion": (4, 4),
            "GHISACASIA_Spectroradiometer": (6, 5),
            "GHISACCVDESIS": (4, 4),
        }

    def test_dataset_and_collection_metadata(self, ghisa_dir):
        loader, _ = load(ghisa_dir)
        datasets = loader.datasets()
        assert datasets["GHISACONUS"].doi == "10.5067/Community/GHISA/GHISACONUS.001"
        assert datasets["GHISACASIA_Hyperion"].doi == "10.5067/Community/GHISA/GHISACASIA.001"
        assert datasets["GHISACASIA_Spectroradiometer"].doi == datasets["GHISACASIA_Hyperion"].doi
        assert datasets["GHISACCVDESIS"].doi == "10.5067/Community/GHISA/GHISACCVDESIS.001"
        assert "Thenkabail" in (datasets["GHISACONUS"].citation or "")
        assert all(d.license == GHISA_LICENSE for d in datasets.values())
        assert datasets["GHISACONUS"].inclusion == Inclusion.COMPLETE
        asd = datasets["GHISACASIA_Spectroradiometer"]
        assert asd.inclusion == Inclusion.SUBSET and asd.inclusion_notes
        info = loader.collection_info()
        assert info.license == GHISA_LICENSE
        assert GHISA_LICENSE in info.license_refs
        assert "without restriction" in (info.license_refs[GHISA_LICENSE].text or "")
        # The headerless ASD column is the one exclusion and is named.
        assert info.inclusion == Inclusion.SUBSET
        assert "Cotton_Reflectance_Galaba_2006 column G" in (info.inclusion_notes or "")

    def test_round_trip_writes_a_conformant_file(self, ghisa_dir, tmp_path):
        loader = GhisaLoader()
        records = list(loader.load(ghisa_dir))
        out = tmp_path / "out" / "ghisa.parquet"
        out.parent.mkdir()
        write_collection(records, out, loader.collection_info(), loader.datasets())
        footer = read_footer(out)
        assert footer["collection"]["id"] == "ghisa"
        assert set(footer["datasets"]) == set(loader.datasets())


class TestConus:
    def test_values_scaled_from_percent_and_na_masked(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACONUS_1466"]
        assert r.original_id == "1466"
        assert r.dataset_id == "GHISACONUS"
        assert r.spectral_data.wavelengths == [427, 437, 447, 912, 915, 925, 1003, 2355]
        values = r.spectral_data.values
        assert math.isnan(values[0]) and math.isnan(values[5])
        assert values[1] == pytest.approx(0.1772402206)
        assert r.extra["source_reflectance_divisor"] == 100
        assert r.extra["source_missing_band_count"] == 2
        assert "masked_bands" not in r.extra

    def test_metadata(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACONUS_2001"]
        assert r.material.name == "Winter wheat"
        assert r.material.category == MaterialCategory.VEGETATION
        assert r.measurement.date.isoformat() == "2011-09-10"
        assert r.measurement.processing == ["smoothed"]
        assert r.measurement.instrument == "EO-1 Hyperion"
        assert r.measurement.instrument_type == "imaging_spectrometer"
        assert r.extra["growth_stage"] == "Emerge_VEarly"
        assert r.extra["agroecological_zone"] == 9
        assert r.extra["image_id"] == "EO1H0290292011253110K1_PF2_01"
        assert r.extra["latitude"] == pytest.approx(37.221144)
        assert r.extra["longitude"] == pytest.approx(-97.112233)
        assert "emergence" in r.name

    def test_geometry_from_spaceborne_rule(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACONUS_3005"]
        assert r.measurement.geometry == Geometry.HEMISPHERICAL_DIRECTIONAL
        assert r.measurement.light_source == "sun"
        assert r.extra["geometry_rule"].startswith("spaceborne_surface_reflectance")

    def test_fraction_scaled_row_fails_the_scale_check(self, ghisa_dir):
        csv = ghisa_dir / GHISA_FILES["GHISACONUS"]
        text = csv.read_text().replace(
            "NA,17.6994692,15.69562175,40.2,40.9,NA,41.33,10.1",
            "NA,0.176994692,0.1569562175,0.402,0.409,NA,0.4133,0.101",
        )
        csv.write_text(text)
        loader, records = load(ghisa_dir)
        assert "ghisa:GHISACONUS_3005" not in records
        assert loader.fatal_error_count == 1

    def test_missing_header_is_fatal(self, ghisa_dir):
        csv = ghisa_dir / GHISA_FILES["GHISACONUS"]
        csv.write_text(csv.read_text().replace("UniqueID", "ID"))
        loader, records = load(ghisa_dir)
        assert not any(k.startswith("ghisa:GHISACONUS_") for k in records)
        assert loader.fatal_error_count == 1

    def test_truncated_file_is_fatal(self, ghisa_dir):
        # An interrupted download cuts the last row short: its missing bands
        # must not be written as NaN.
        csv = ghisa_dir / GHISA_FILES["GHISACONUS"]
        text = csv.read_text()
        csv.write_text(text[: text.index("40.2,40.9,NA,41.33")])
        loader, records = load(ghisa_dir)
        assert "ghisa:GHISACONUS_3005" not in records
        assert loader.fatal_error_count == 1

    def test_trailing_empty_cells_are_accepted(self, ghisa_dir):
        csv = ghisa_dir / GHISA_FILES["GHISACONUS"]
        lines = csv.read_text().splitlines()
        csv.write_text("\n".join(line + ",," for line in lines) + "\n")
        loader, records = load(ghisa_dir)
        assert loader.fatal_error_count == 0
        assert "ghisa:GHISACONUS_3005" in records


class TestCasiaHyperion:
    def test_band_numbers_map_to_hyperion_centres(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACASIA_Hyperion_2007-05-29_647"]
        assert r.original_id == "Hyperion_29May/647"
        assert r.spectral_data.wavelengths == [
            426.82,
            436.99,
            925.41,
            932.64,
            1477.43,
            2345.11,
            2355.21,
        ]
        assert r.extra["hyperion_bands"] == [8, 9, 57, 79, 133, 219, 220]
        assert r.spectral_data.values[0] == pytest.approx(0.191)
        assert r.extra["source_reflectance_divisor"] == 100

    def test_rounded_band_centres_match_conus_labels(self):
        # GHISACONUS labels its columns with the rounded centres of the same bands.
        assert round(HYPERION_BAND_CENTRES_NM[8]) == 427
        assert round(HYPERION_BAND_CENTRES_NM[77]) == 912
        assert round(HYPERION_BAND_CENTRES_NM[56]) == 915
        assert len(HYPERION_BAND_CENTRES_NM) == 198

    def test_scene_date_plot_and_zero_values(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACASIA_Hyperion_2007-08-01_647"]
        assert r.measurement.date.isoformat() == "2007-08-01"
        assert r.measurement.processing == []
        assert r.measurement.geometry == Geometry.HEMISPHERICAL_DIRECTIONAL
        assert r.sample.id == "647"
        assert r.sample.origin == "Galaba, Uzbekistan, Central Asia"
        assert r.extra["study_area"] == "Galaba"
        # Exact zeros in the Hyperion sheets lie on the coarse SWIR
        # quantisation grid and are kept as published.
        assert r.spectral_data.values[-2:] == [0.0, 0.0]

    def test_unknown_band_number_is_fatal(self, ghisa_dir):
        write_casia_hyperion(
            ghisa_dir / GHISA_FILES["GHISACASIA_Hyperion"], bands=[8, 9, 60, 79, 133, 219, 220]
        )
        loader, records = load(ghisa_dir)
        assert not any("Hyperion_2007" in k for k in records)
        assert loader.fatal_error_count == 1


class TestCasiaAsd:
    def test_transposed_columns_and_metadata(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACASIA_Spectroradiometer_Cotton_Reflectance_Galaba_2006_C1A_127"]
        assert r.original_id == "Cotton_Reflectance_Galaba_2006/C1A/127"
        assert r.spectral_data.wavelengths == ASD_WAVELENGTHS
        assert r.spectral_data.values[0] == pytest.approx(0.0588)
        assert "source_reflectance_divisor" not in r.extra  # already fractions
        assert r.measurement.date.isoformat() == "2006-05-07"
        assert r.measurement.geometry == Geometry.UNKNOWN
        assert r.extra["geometry_rule"].startswith("undocumented_field_setup")
        assert r.measurement.instrument_type == "field_spectrometer"
        assert r.measurement.processing == ["resampled"]
        assert r.measurement.venue == "field"
        assert r.sample.id == "C1A"
        assert r.extra["latitude"] == pytest.approx(40.39653)
        assert r.extra["longitude"] == pytest.approx(68.82559)
        assert r.extra["source_column"] == "D"

    def test_zero_fills_and_out_of_window_values_are_masked(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACASIA_Spectroradiometer_Cotton_Reflectance_Galaba_2006_C1A_126"]
        values = r.spectral_data.values
        assert math.isnan(values[4])  # exact 0 at 1381 nm
        assert math.isnan(values[5])  # 25.48 at 1881 nm
        assert math.isnan(values[6])  # 1.2363 at 2491 nm, above the 1.2 window
        assert values[3] == pytest.approx(0.45)
        assert r.extra["masked_band_count"] == 3
        assert r.extra["masked_bands"] == [[1381.0, 0.0], [1881.0, 25.4799], [2491.0, 1.2363]]
        # No coordinates for this column in the source.
        assert "latitude" not in r.extra

    def test_rejected_spectra_left_out_and_reported(self, ghisa_dir, monkeypatch):
        key = "Cotton_Reflectance_Galaba_2006/C1A/127"
        monkeypatch.setattr(ghisa, "_ASD_REJECTED", {key: "flat like a reference panel"})
        loader, records = load(ghisa_dir)
        assert not any(r.original_id == key for r in records.values())
        assert loader.fatal_error_count == 0
        info = loader.collection_info()
        assert info.inclusion == Inclusion.SUBSET
        assert f"{key} (flat like a reference panel)" in info.inclusion_notes
        asd = loader.datasets()["GHISACASIA_Spectroradiometer"]
        assert asd.inclusion == Inclusion.SUBSET
        assert asd.spectra_available == asd.spectra_included + 2  # + the unlabelled column

    def test_real_rejections_name_real_spectra(self):
        # Keys must match the ids _iter_casia_asd builds: '<sheet>/<plot>/<day>'.
        for key in ghisa._ASD_REJECTED:
            sheet, plot, day = key.split("/")
            assert "_Reflectance_" in sheet and plot and day.isdigit()

    def test_unlabelled_and_empty_columns_are_not_spectra(self, ghisa_dir):
        _, records = load(ghisa_dir)
        assert not any("C2A" in k or "C2B" in k for k in records)

    def test_utm_coordinates_kept_as_published(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACASIA_Spectroradiometer_Wheat_Reflectance_Gal_Kuv_2007_GW1B_156"]
        assert r.original_id == "Wheat_Reflectance_Gal&Kuv_2007/GW1B/156"
        assert r.extra["utm_northing_m"] == 4471918
        assert r.extra["utm_easting_m"] == 487286
        assert "zone is not stated" in r.extra["coordinate_note"]
        assert "latitude" not in r.extra
        assert r.measurement.date.isoformat() == "2007-06-05"
        assert r.sample.origin == "Galaba & Kuva farm, Uzbekistan, Central Asia"

    def test_corrected_plot_id(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACASIA_Spectroradiometer_Alfalfa_Reflectance_Kuva_2006_A2A_166"]
        assert r.extra["plot_id"] == "A2A"
        assert r.extra["corrected_plot_id"] == "A3A"
        assert r.sample.id == "A3A"
        assert r.material.name == "Alfalfa"


class TestDesis:
    def test_percent_scaled_and_overcorrected_bands_masked(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACCVDESIS_140"]
        assert r.spectral_data.wavelengths == [403, 410, 421, 800, 1000]
        values = r.spectral_data.values
        assert math.isnan(values[0]) and math.isnan(values[1])
        assert values[2] == pytest.approx(0.0625)
        assert r.extra["masked_bands"] == [[403.0, -47.14], [410.0, -28.77]]
        assert r.extra["source_reflectance_divisor"] == 100

    def test_metadata_and_geometry(self, ghisa_dir):
        _, records = load(ghisa_dir)
        r = records["ghisa:GHISACCVDESIS_1"]
        assert r.material.name == "Cotton"
        assert r.material.category == MaterialCategory.VEGETATION
        assert r.measurement.geometry == Geometry.HEMISPHERICAL_DIRECTIONAL
        assert "DESIS" in r.extra["geometry_rule"]
        assert r.measurement.date is None
        assert r.extra["acquisition_year"] == 2021
        assert r.extra["acquisition_month"] == "August"
        assert r.extra["sensor_product"] == "desis_4bin"
        assert r.extra["latitude"] == pytest.approx(37.07)

    def test_non_crop_classes_are_other(self, ghisa_dir):
        _, records = load(ghisa_dir)
        fallow = records["ghisa:GHISACCVDESIS_342"]
        assert fallow.material.category == MaterialCategory.OTHER
        assert "fallow" in (fallow.material.subcategory or "")
        assert records["ghisa:GHISACCVDESIS_400"].material.category == MaterialCategory.OTHER

    def test_unknown_class_is_fatal(self, ghisa_dir):
        write_desis(ghisa_dir / GHISA_FILES["GHISACCVDESIS"], extra_class="bananas")
        loader, _ = load(ghisa_dir)
        assert loader.fatal_error_count == 1


class TestMissingFilesAndDownload:
    def test_missing_file_is_fatal_but_others_load(self, ghisa_dir):
        (ghisa_dir / GHISA_FILES["GHISACCVDESIS"]).unlink()
        loader, records = load(ghisa_dir)
        assert loader.fatal_error_count == 1
        assert "ghisa:GHISACONUS_1466" in records
        assert "GHISACCVDESIS" not in loader.datasets()

    def test_loader_accepts_parent_directory(self, ghisa_dir, tmp_path):
        parent = tmp_path / "raw"
        shutil.copytree(ghisa_dir, parent / "ghisa", ignore=shutil.ignore_patterns("raw"))
        loader, records = load(parent)
        assert loader.fatal_error_count == 0
        assert len(records) == 16

    def test_no_auto_download(self):
        assert GhisaLoader().supports_auto_download is False

    def test_download_explains_where_to_get_the_files(self, tmp_path, monkeypatch):
        def no_network(*args, **kwargs):
            raise AssertionError("GHISA download must not touch the network")

        monkeypatch.setattr(urllib.request, "urlopen", no_network)
        target = tmp_path / "ghisa"
        with pytest.raises(FileNotFoundError) as err:
            GhisaLoader().download(target)
        message = str(err.value)
        for name in GHISA_FILES.values():
            assert name in message
        assert "lpcloud-ghisaconus-001" in message
        assert "lpcloud-ghisacasia-001" in message
        assert "lpcloud-ghisaccvdesis-001" in message
        assert "Earthdata login" in message
        assert str(target) in message

    @pytest.mark.parametrize(
        "content",
        [b"<html>Earthdata Login</html>", b"PK\x03\x04truncated"],
        ids=["web-page", "truncated"],
    )
    def test_unreadable_workbook_is_fatal_not_a_crash(self, ghisa_dir, content):
        (ghisa_dir / GHISA_FILES["GHISACASIA_Spectroradiometer"]).write_bytes(content)
        loader, records = load(ghisa_dir)
        assert loader.fatal_error_count == 1
        assert "ghisa:GHISACONUS_1466" in records
        assert "GHISACASIA_Spectroradiometer" not in loader.datasets()

    def test_truncated_workbook_is_fatal_not_a_crash(self, ghisa_dir):
        path = ghisa_dir / GHISA_FILES["GHISACCVDESIS"]
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])
        loader, _ = load(ghisa_dir)
        assert loader.fatal_error_count == 1

    def test_cli_download_reports_missing_files_without_traceback(self, tmp_path):
        from click.testing import CliRunner

        from openspeclib.cli import main

        target = tmp_path / "raw" / "ghisa"
        result = CliRunner().invoke(
            main, ["download", "--source", "ghisa", "--target", str(target)]
        )
        assert result.exit_code == 1
        assert not isinstance(result.exception, FileNotFoundError)
        assert "Traceback" not in result.output
        assert "Earthdata login" in result.output
        assert GHISA_FILES["GHISACONUS"] in result.output
        assert target.is_dir()

    def test_cli_download_succeeds_when_files_present(self, pinned_to_fixtures):
        from click.testing import CliRunner

        from openspeclib.cli import main

        result = CliRunner().invoke(
            main, ["download", "--source", "ghisa", "--target", str(pinned_to_fixtures)]
        )
        assert result.exit_code == 0, result.output
        assert f"Data directory: {pinned_to_fixtures}" in result.output

    def test_download_returns_directory_when_files_present(self, pinned_to_fixtures):
        assert GhisaLoader().download(pinned_to_fixtures) == pinned_to_fixtures

    def test_download_accepts_parent_directory(self, pinned_to_fixtures, tmp_path):
        parent = tmp_path / "raw"
        shutil.copytree(pinned_to_fixtures, parent / "ghisa", ignore=shutil.ignore_patterns("raw"))
        assert GhisaLoader().download(parent) == parent / "ghisa"

    def test_pins_cover_every_file(self):
        assert set(GHISA_SHA256) == set(GHISA_FILES)
        for digest in GHISA_SHA256.values():
            assert re.fullmatch(r"[0-9a-f]{64}", digest)
        assert len(set(GHISA_SHA256.values())) == len(GHISA_SHA256)

    def test_download_rejects_files_that_are_not_the_published_ones(self, ghisa_dir):
        # The fixtures are not the real V001 files, so every pin fails.
        with pytest.raises(GhisaChecksumError) as err:
            GhisaLoader().download(ghisa_dir)
        message = str(err.value)
        for name in GHISA_FILES.values():
            assert name in message
        assert "Download them again" in message

    def test_download_names_only_the_changed_file(self, pinned_to_fixtures):
        # A login page saved under the product's name (or a half-copied file
        # from a mirror) must stop the build before ingest.
        changed = GHISA_FILES["GHISACCVDESIS"]
        (pinned_to_fixtures / changed).write_bytes(b"<html>Earthdata Login</html>")
        with pytest.raises(GhisaChecksumError) as err:
            GhisaLoader().download(pinned_to_fixtures)
        message = str(err.value)
        assert changed in message
        assert GHISA_FILES["GHISACONUS"] not in message
        bad = hashlib.sha256(b"<html>Earthdata Login</html>").hexdigest()
        assert bad in message

    def test_cli_download_reports_checksum_mismatch_without_traceback(self, ghisa_dir):
        from click.testing import CliRunner

        from openspeclib.cli import main

        result = CliRunner().invoke(
            main, ["download", "--source", "ghisa", "--target", str(ghisa_dir)]
        )
        assert result.exit_code == 1
        assert not isinstance(result.exception, GhisaChecksumError)
        assert "Traceback" not in result.output
        assert "not the published V001 files" in result.output

    def test_registered_in_cli(self):
        from openspeclib.cli import LOADERS, _get_loader

        assert LOADERS["ghisa"] == "openspeclib.loaders.ghisa:GhisaLoader"
        assert isinstance(_get_loader("ghisa"), GhisaLoader)


class TestCleanValues:
    def test_missing_zero_fill_and_window(self):
        values, extra = clean_values(
            [400.0, 500.0, 600.0, 700.0, 800.0],
            ["NA", 0.0, -0.1, 0.5, None],
            1,
            zero_is_fill=True,
        )
        assert [math.isnan(v) for v in values] == [True, True, True, False, True]
        assert extra == {
            "source_missing_band_count": 2,
            "masked_band_count": 2,
            "masked_bands": [[500.0, 0.0], [600.0, -0.1]],
        }

    def test_percent_and_zero_kept_when_not_fill(self):
        values, extra = clean_values([400.0, 500.0], [0, 50], 100)
        assert values == [0.0, 0.5]
        assert extra == {"source_reflectance_divisor": 100}
