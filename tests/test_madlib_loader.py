"""Tests for the MADLib (MArine Debris hyperspectral reference Library) loader."""

import hashlib
import http.client
import io
import math
import shutil
import urllib.error
from pathlib import Path

import pytest

from openspeclib.loaders import madlib
from openspeclib.loaders.madlib import MadlibLoader, SourceFile, download_file
from openspeclib.models import (
    CollectionMetadata,
    Geometry,
    Inclusion,
    MaterialCategory,
    Quantity,
    WavelengthUnit,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "madlib"


def _load(source_dir: Path = FIXTURE_DIR) -> tuple[MadlibLoader, dict]:
    loader = MadlibLoader()
    records = {r.id: r for r in loader.load(source_dir)}
    return loader, records


def _copy_fixture(tmp_path: Path) -> Path:
    for name in (madlib.SPECTRA_FILE, madlib.METADATA_FILE):
        shutil.copy(FIXTURE_DIR / name, tmp_path / name)
    return tmp_path


def _append_spectral_line(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _nan_equal(a: list[float], b: list[float]) -> bool:
    return len(a) == len(b) and all(
        (math.isnan(x) and math.isnan(y)) or math.isclose(x, y) for x, y in zip(a, b)
    )


class TestParsing:
    def test_one_record_per_sample_with_data(self):
        loader, records = _load()
        assert sorted(records) == [
            "madlib:12_1076",
            "madlib:12_270",
            "madlib:12_36",
            "madlib:13_220",
            "madlib:1_1",
            "madlib:4_3",
            "madlib:5_1",
        ]
        assert loader.fatal_error_count == 0
        # Median rows are excluded; the all-NaN Mean row of 5/2 has no data.
        assert loader.stats == {"median_rows_excluded": 7, "no_data": 1}

    def test_ids_and_basic_fields(self):
        _, records = _load()
        r = records["madlib:12_270"]
        assert r.collection == "madlib"
        assert r.original_id == "12_270"
        assert r.sample.id == "12_270"
        assert r.dataset_id == "ds12"
        assert r.license == "CC-BY-4.0"
        assert r.name == "PETa sheet, submerged 40 mm, lab weathered (MADLib 12/270)"

    def test_reflectance_fraction_in_nm_unscaled(self):
        _, records = _load()
        r = records["madlib:5_1"]
        assert r.measurement.quantity is Quantity.REFLECTANCE
        assert r.spectral_data.wavelength_unit is WavelengthUnit.NANOMETERS
        assert r.spectral_data.wavelengths == [float(w) for w in range(400, 408)]
        assert r.spectral_data.values == pytest.approx(
            [0.31, 0.32, 0.33, 0.34, 0.35, 0.36, 0.37, 0.38]
        )
        assert r.extra["source_reflectance_divisor"] == 1

    def test_nan_padding_trimmed_and_internal_nan_kept(self):
        _, records = _load()
        r = records["madlib:1_1"]
        assert r.spectral_data.wavelengths == [401.0, 402.0, 403.0, 404.0, 405.0, 406.0]
        assert r.spectral_data.values == pytest.approx([0.21, 0.22, 0.23, 0.24, 0.25, 0.26])
        gappy = records["madlib:13_220"]
        assert gappy.spectral_data.wavelengths == [403.0, 404.0, 405.0, 406.0, 407.0]
        assert _nan_equal(gappy.spectral_data.values, [0.7, 0.74, math.nan, math.nan, 1.63])

    def test_sentinel_masked_as_nan(self):
        _, records = _load()
        values = records["madlib:12_270"].spectral_data.values
        assert math.isnan(values[4])
        assert all(abs(v) < 1e10 for v in values if not math.isnan(v))

    def test_stddev_from_stdev_row(self):
        _, records = _load()
        mean = records["madlib:12_270"]
        assert mean.measurement.processing == ["averaged"]
        stddev = mean.spectral_data.values_stddev
        assert [s for i, s in enumerate(stddev) if i != 4] == pytest.approx(
            [0.005, 0.006, 0.007, 0.008, 0.01, 0.011, 0.012]
        )
        # Band 4's value is a masked sentinel, so its deviation is masked too.
        assert math.isnan(stddev[4])
        assert mean.extra["stddev_masked_band_count"] == 1
        # Trimmed to the same bands as the values; an all-NaN StDev row gives none.
        assert records["madlib:1_1"].spectral_data.values_stddev is None
        assert records["madlib:12_1076"].spectral_data.values_stddev is None

    def test_single_row(self):
        _, records = _load()
        r = records["madlib:4_3"]
        assert r.measurement.processing == []
        assert r.spectral_data.values_stddev is None
        assert r.spectral_data.wavelengths == [402.0, 403.0, 404.0]
        assert r.extra["madlib_data_type"] == "Single"
        assert r.extra["replicates"] == 1


class TestMetadata:
    def test_geometry_from_setup_metadata(self):
        _, records = _load()
        indoor = records["madlib:12_270"]
        assert indoor.measurement.geometry is Geometry.BICONICAL
        assert indoor.extra["geometry_rule"] == "indoor_lamp_conical_view"
        assert indoor.measurement.light_source == "lamp"
        assert indoor.measurement.venue == "indoors"
        outdoor = records["madlib:5_1"]
        assert outdoor.measurement.geometry is Geometry.HEMISPHERICAL_CONICAL
        assert outdoor.extra["geometry_rule"] == "outdoor_sun_conical_view"
        assert outdoor.extra["viewing_angle_deg"] == 15
        assert outdoor.measurement.light_source == "sun"
        # No field of view recorded: the setup is not documented.
        no_fov = records["madlib:12_36"]
        assert no_fov.measurement.geometry is Geometry.UNKNOWN
        assert no_fov.extra["geometry_rule"] == "setup_not_documented"

    def test_geometry_rule_rejects_inconsistent_setup(self):
        meta = {"Setting": "Outdoors", "Lighting": "Halogen Tungsten Lamp(s)", "FoV (deg)": "8"}
        assert madlib.geometry_rule(meta) == "setup_not_documented"

    def test_instrument_and_reference(self):
        _, records = _load()
        asd = records["madlib:1_1"].measurement
        assert asd.instrument == "Analytical Spectral Devices (ASD) FieldSpec 4 Spectroradiometer"
        assert asd.instrument_type == "field_spectrometer"
        assert asd.reference == "barium_sulfate"
        assert records["madlib:5_1"].measurement.reference == "spectralon"
        spectrix = records["madlib:4_3"].measurement
        assert spectrix.instrument == "Spectrix"
        assert spectrix.instrument_type is None
        assert spectrix.reference is None

    def test_material_categories(self):
        _, records = _load()
        pet = records["madlib:12_270"].material
        assert pet.category is MaterialCategory.MAN_MADE
        assert pet.name == "PETa sheet"
        assert pet.subcategory == "PETa"
        assert "plastic" in pet.keywords and "submerged" in pet.keywords
        assert records["madlib:13_220"].material.name == "Metal"
        assert records["madlib:13_220"].material.category is MaterialCategory.MAN_MADE
        assert records["madlib:12_1076"].material.category is MaterialCategory.NPV
        background = records["madlib:12_36"].material
        assert background.category is MaterialCategory.WATER
        assert background.subcategory == "background"
        assert records["madlib:4_3"].material.name == "Bottle"

    def test_material_for_unnamed_debris_and_dry_background(self):
        assert madlib.material_for({}).name == "Marine debris"
        dry = madlib.material_for({"Object Type": "Background", "Aqueous State": "Dry"})
        assert dry.category is MaterialCategory.OTHER
        plate = madlib.material_for({"Polymer Type": "HDPE", "Object Type": "ManufacturedPlate"})
        assert plate.name == "HDPE manufactured plate"
        covid = madlib.material_for({"Object Type": "COVIDTest"})
        assert covid.name == "COVID test"

    def test_conditions_in_extra_and_sample(self):
        _, records = _load()
        r = records["madlib:12_270"]
        assert r.extra["aqueous_state"] == "Submerged"
        assert r.extra["submergence_depth_mm"] == 40
        assert r.extra["water_type"] == "Seawater"
        assert r.extra["tsm_mg_per_l"] == 16
        assert r.extra["algal_cell_density_cells_per_ml"] == 3000
        assert r.extra["weathering_state"] == "Lab Weathered"
        assert r.extra["lab_weathering_type"] == "Biofouled - Rough"
        assert r.extra["glass_present"] is True
        assert r.extra["colors"] == ["transparent"]
        assert r.extra["madlib_dataset_number"] == 12
        assert r.extra["madlib_sample_number"] == "270"
        assert "Polymer Type" not in r.extra and "fov_deg" in r.extra
        assert r.sample.origin == "Carat"
        assert r.sample.particle_size == "Macro; 60 x 60 mm"
        assert r.sample.preparation == (
            "Lab Weathered (Biofouled - Rough); Submerged 40 mm in Seawater"
        )
        assert records["madlib:12_1076"].extra["glass_present"] is False
        # Whitespace in source values is stripped; NaN values are left out.
        metal = records["madlib:13_220"]
        assert metal.extra["object_state"] == "Top_Side"
        assert "lab_weathering_type" not in metal.extra

    def test_flag_becomes_quality_note(self):
        _, records = _load()
        assert records["madlib:13_220"].extra["madlib_flag"] == 1
        assert "50%" in (records["madlib:13_220"].quality.notes or "")
        assert records["madlib:5_1"].quality.notes is None


class TestCollectionAndDatasets:
    def test_datasets_and_inclusion(self):
        loader, _ = _load()
        datasets = loader.datasets()
        assert sorted(datasets) == ["ds01", "ds04", "ds05", "ds12", "ds13"]
        ds05 = datasets["ds05"]
        assert ds05.spectra_available == 2
        assert ds05.spectra_included == 1
        assert ds05.inclusion is Inclusion.SUBSET
        assert ds05.doi == "10.1016/j.jhazmat.2020.124290"
        assert ds05.license == "CC-BY-4.0"
        assert "Garaba" in (ds05.citation or "")
        assert datasets["ds12"].inclusion is Inclusion.COMPLETE
        assert datasets["ds12"].spectra_included == 3

    def test_collection_info(self):
        loader, _ = _load()
        info = loader.collection_info()
        assert info.id == "madlib"
        assert info.doi == "10.4121/059551d3-2383-4e20-af2d-011c9a59d3ac.v1"
        assert info.license == "CC-BY-4.0"
        assert info.inclusion is Inclusion.SUBSET
        assert "Median" in (info.inclusion_notes or "")
        assert "1 Mean rows in which every band is NaN (1 in dataset 5)" in (
            info.inclusion_notes or ""
        )
        # The footer metadata validates as a whole.
        CollectionMetadata(collection=info, datasets=loader.datasets())

    def test_accepts_parent_directory(self, tmp_path):
        sub = tmp_path / "madlib"
        sub.mkdir()
        _copy_fixture(sub)
        _, records = _load(tmp_path)
        assert len(records) == 7


class TestMalformedInput:
    def test_missing_files(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="MADLibSpectralData.csv"):
            list(MadlibLoader().load(tmp_path))

    def test_bad_header(self, tmp_path):
        src = _copy_fixture(tmp_path)
        path = src / madlib.SPECTRA_FILE
        path.write_text(path.read_text().replace("x403", "band403", 1))
        with pytest.raises(ValueError, match="unexpected band column"):
            list(MadlibLoader().load(src))

    @pytest.mark.parametrize(
        ("line", "counter"),
        [
            ("Mean,12,999,5,0,0.1,0.1,oops,0.1,0.1,0.1,0.1,0.1", "malformed_rows"),
            ("Mean,12,998,5,0,0.1,0.1,0.1", "malformed_rows"),
            ("Average,12,997,5,0,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1", "malformed_rows"),
            ("Mean,12,996,5,0,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1", "no_metadata"),
            ("Mean,14,1,5,0,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1", "unknown_dataset"),
            ("Mean,12,270,5,0,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1", "duplicate_rows"),
            ("Single,12,270,1,0,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1", "duplicate_rows"),
            ("Mean,12,36,5,2,0.1,0.1,0.1,0.1,0.1,0.1,0.1,0.1", "duplicate_rows"),
        ],
    )
    def test_bad_rows_are_fatal(self, tmp_path, line, counter):
        src = _copy_fixture(tmp_path)
        _append_spectral_line(src / madlib.SPECTRA_FILE, line)
        loader = MadlibLoader()
        records = list(loader.load(src))
        assert len(records) == 7
        assert loader.stats[counter] == 1
        assert loader.fatal_error_count == 1

    def test_empty_spectral_file(self, tmp_path):
        src = _copy_fixture(tmp_path)
        (src / madlib.SPECTRA_FILE).write_text("")
        with pytest.raises(ValueError, match="empty file"):
            list(MadlibLoader().load(src))

    def test_non_integer_metadata_dataset_number(self, tmp_path):
        src = _copy_fixture(tmp_path)
        path = src / madlib.METADATA_FILE
        path.write_text(path.read_text().replace("\n4,3,", "\nx,3,", 1))
        with pytest.raises(ValueError, match=r"MADLibMetaData.csv line 3: DataSetNumber 'x'"):
            list(MadlibLoader().load(src))

    def test_invalid_flag_fails_record(self, tmp_path):
        src = _copy_fixture(tmp_path)
        path = src / madlib.SPECTRA_FILE
        path.write_text(path.read_text().replace("Mean,5,1,10,0,", "Mean,5,1,10,yes,"))
        loader = MadlibLoader()
        records = list(loader.load(src))
        assert "madlib:5_1" not in {r.id for r in records}
        assert loader.stats["build_failed"] == 1
        assert loader.fatal_error_count == 1


class _FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, status: int = 200) -> None:
        super().__init__(data)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class _FailingResponse(_FakeResponse):
    """Returns ``data`` in one chunk, then raises ``error`` on the next read."""

    def __init__(self, data: bytes, error: Exception, status: int = 200) -> None:
        super().__init__(data, status)
        self._error = error
        self._sent = False

    def read(self, size: int = -1) -> bytes:
        if self._sent:
            raise self._error
        self._sent = True
        return super().read(size)


def _source(data: bytes) -> SourceFile:
    return SourceFile("file.csv", "uuid-1", len(data), hashlib.md5(data).hexdigest())


class TestDownload:
    DATA = b"DataType,DatasetNumber\n" * 50

    def _patch(self, monkeypatch, responses):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(dict(request.header_items()))
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(madlib.urllib.request, "urlopen", fake_urlopen)
        return calls

    def test_fresh_download_verified_and_renamed(self, tmp_path, monkeypatch):
        calls = self._patch(monkeypatch, [_FakeResponse(self.DATA)])
        dest = tmp_path / "file.csv"
        download_file(_source(self.DATA), dest)
        assert dest.read_bytes() == self.DATA
        assert not (tmp_path / "file.csv.part").exists()
        assert "Range" not in calls[0]

    def test_complete_file_is_skipped(self, tmp_path, monkeypatch):
        calls = self._patch(monkeypatch, [])
        dest = tmp_path / "file.csv"
        dest.write_bytes(self.DATA)
        download_file(_source(self.DATA), dest)
        assert calls == []

    def test_resumes_partial_download(self, tmp_path, monkeypatch):
        calls = self._patch(monkeypatch, [_FakeResponse(self.DATA[100:], status=206)])
        (tmp_path / "file.csv.part").write_bytes(self.DATA[:100])
        dest = tmp_path / "file.csv"
        download_file(_source(self.DATA), dest)
        assert calls[0]["Range"] == "bytes=100-"
        assert dest.read_bytes() == self.DATA

    def test_restarts_when_range_ignored(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [_FakeResponse(self.DATA, status=200)])
        (tmp_path / "file.csv.part").write_bytes(b"garbage")
        dest = tmp_path / "file.csv"
        download_file(_source(self.DATA), dest)
        assert dest.read_bytes() == self.DATA

    def test_corrupt_existing_file_is_refetched(self, tmp_path, monkeypatch):
        calls = self._patch(monkeypatch, [_FakeResponse(self.DATA)])
        dest = tmp_path / "file.csv"
        dest.write_bytes(b"x" * len(self.DATA))
        download_file(_source(self.DATA), dest)
        assert len(calls) == 1
        assert dest.read_bytes() == self.DATA

    def test_checksum_mismatch_fails_and_cleans_up(self, tmp_path, monkeypatch):
        bad = b"Y" * len(self.DATA)
        self._patch(monkeypatch, [_FakeResponse(bad)])
        dest = tmp_path / "file.csv"
        with pytest.raises(RuntimeError, match="MD5"):
            download_file(_source(self.DATA), dest)
        assert not dest.exists()
        assert not (tmp_path / "file.csv.part").exists()

    def test_truncated_download_keeps_part_and_resumes(self, tmp_path, monkeypatch):
        # A body cut short (urllib returns it without an error) keeps the .part,
        # and the next run resumes it with a Range request.
        calls = self._patch(
            monkeypatch,
            [_FakeResponse(self.DATA[:10]), _FakeResponse(self.DATA[10:], status=206)],
        )
        dest = tmp_path / "file.csv"
        with pytest.raises(RuntimeError, match="re-run to resume"):
            download_file(_source(self.DATA), dest)
        assert (tmp_path / "file.csv.part").read_bytes() == self.DATA[:10]
        download_file(_source(self.DATA), dest)
        assert calls[1]["Range"] == "bytes=10-"
        assert dest.read_bytes() == self.DATA
        assert not (tmp_path / "file.csv.part").exists()

    def test_overlong_download_fails_and_cleans_up(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [_FakeResponse(self.DATA + b"extra")])
        with pytest.raises(RuntimeError, match="expected"):
            download_file(_source(self.DATA), tmp_path / "file.csv")
        assert not (tmp_path / "file.csv.part").exists()

    @pytest.mark.parametrize(
        "error",
        [
            TimeoutError("timed out"),
            ConnectionResetError(54, "Connection reset by peer"),
            http.client.IncompleteRead(b"", 100),
        ],
    )
    def test_interrupted_read_is_reported_and_resumable(self, tmp_path, monkeypatch, error):
        self._patch(monkeypatch, [_FailingResponse(self.DATA[:1000], error)])
        dest = tmp_path / "file.csv"
        with pytest.raises(RuntimeError, match="interrupted.*re-run to resume"):
            download_file(_source(self.DATA), dest)
        assert (tmp_path / "file.csv.part").read_bytes() == self.DATA[:1000]
        assert not dest.exists()

    def test_connect_timeout_is_reported(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [urllib.error.URLError(TimeoutError("timed out"))])
        with pytest.raises(RuntimeError, match="timed out"):
            download_file(_source(self.DATA), tmp_path / "file.csv")

    def test_stale_part_after_416_restarts_once(self, tmp_path, monkeypatch):
        error = urllib.error.HTTPError("https://data.4tu.nl/x", 416, "Range", {}, None)
        calls = self._patch(monkeypatch, [error, _FakeResponse(self.DATA)])
        (tmp_path / "file.csv.part").write_bytes(b"stale")
        dest = tmp_path / "file.csv"
        download_file(_source(self.DATA), dest)
        assert calls[0]["Range"] == "bytes=5-"
        assert "Range" not in calls[1]
        assert dest.read_bytes() == self.DATA

    def test_complete_part_is_renamed_without_refetching(self, tmp_path, monkeypatch):
        calls = self._patch(monkeypatch, [])
        (tmp_path / "file.csv.part").write_bytes(self.DATA)
        dest = tmp_path / "file.csv"
        download_file(_source(self.DATA), dest)
        assert calls == []
        assert dest.read_bytes() == self.DATA
        assert not (tmp_path / "file.csv.part").exists()

    def test_resume_with_md5_mismatch_cleans_up(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [_FakeResponse(self.DATA[100:], status=206)])
        (tmp_path / "file.csv.part").write_bytes(b"z" * 100)
        with pytest.raises(RuntimeError, match="MD5"):
            download_file(_source(self.DATA), tmp_path / "file.csv")
        assert not (tmp_path / "file.csv.part").exists()

    def test_http_error_is_reported(self, tmp_path, monkeypatch):
        error = urllib.error.HTTPError("https://data.4tu.nl/x", 503, "Unavailable", {}, None)
        self._patch(monkeypatch, [error])
        with pytest.raises(RuntimeError, match="HTTP 503"):
            download_file(_source(self.DATA), tmp_path / "file.csv")

    def test_loader_download_resumes_after_a_dropped_connection(self, tmp_path, monkeypatch):
        monkeypatch.setattr(madlib, "MADLIB_FILES", (_source(self.DATA),))
        calls = self._patch(
            monkeypatch,
            [
                urllib.error.HTTPError("https://data.4tu.nl/x", 503, "Unavailable", {}, None),
                _FailingResponse(self.DATA[:1000], ConnectionResetError("reset")),
                _FakeResponse(self.DATA[1000:], status=206),
            ],
        )
        MadlibLoader().download(tmp_path)
        assert (tmp_path / "file.csv").read_bytes() == self.DATA
        assert calls[2]["Range"] == "bytes=1000-"
        assert not (tmp_path / "file.csv.part").exists()

    def test_loader_download_fetches_every_file(self, tmp_path, monkeypatch):
        fetched = []
        monkeypatch.setattr(madlib, "download_file", lambda s, d: fetched.append((s.name, d)))
        out = MadlibLoader().download(tmp_path)
        assert out == tmp_path
        assert [n for n, _ in fetched] == [
            "ReadMe.txt",
            "MADLibMetaData.csv",
            "MADLibSpectralData.csv",
        ]
        assert all(d.parent == tmp_path for _, d in fetched)
        assert all(s.url.startswith("https://data.4tu.nl/file/") for s in madlib.MADLIB_FILES)
