from copy import deepcopy
from unittest.mock import MagicMock

import numpy as np
import pytest
import zarr
from omero.model import ChannelI, LengthI, LogicalChannelI, PixelsI
from omero.model.enums import UnitsLength
from omero.rtypes import rint

from biomero_importer.utils import register


def loaded_pixels(count=2, pixels_id=43):
    """Pixels as getObjects(..., opts={"load_channels": True}) returns them."""
    pixels = PixelsI(pixels_id, True)
    for size in ("SizeT", "SizeC", "SizeZ"):
        getattr(pixels, "set" + size)(rint(1))
    logical = []
    for _ in range(count):
        channel = ChannelI()
        channel.setLogicalChannel(LogicalChannelI())
        pixels.addChannel(channel)
        logical.append(channel.getLogicalChannel())
    return pixels, logical


def loaded_image(image_id, pixels):
    image = MagicMock()
    image.getId.return_value = image_id
    image._obj.getPrimaryPixels.return_value = pixels
    return image


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_registration_persists_channel_wavelengths_without_changing_store(
        tmp_path, zarr_format):
    path = tmp_path / "source.ome.zarr"
    root = zarr.open_group(path, mode="w", zarr_format=zarr_format)
    pixels = np.arange(24, dtype=np.uint16).reshape(1, 2, 1, 3, 4)
    root.create_array("s0", data=pixels)
    attrs = {
        "multiscales": [{
            "axes": [{"name": name} for name in ("t", "c", "z", "y", "x")],
            "datasets": [{"path": "s0", "coordinateTransformations": [
                {"type": "scale", "scale": [1, 1, 2, 1, 1]},
            ]}],
        }],
        "omero": {"channels": [
            {"label": "Green", "excitation_wavelength": 488,
             "emission_wavelength": 520, "emission_wavelength_unit": "nm"},
            {"label": "Red", "excitationWavelength": "561",
             "EmissionWavelength": 0.6,
             "EmissionWavelengthUnit": "micrometer"},
        ]},
    }
    if zarr_format == 3:
        attrs["version"] = "0.5"
        root.attrs["ome"] = attrs
    else:
        attrs["multiscales"][0]["version"] = "0.4"
        root.attrs.update(attrs)
    before = {p.relative_to(path): p.read_bytes()
              for p in path.rglob("*") if p.is_file()}
    omero_pixels, logical = loaded_pixels()
    conn = MagicMock()
    conn.getObjects.return_value = [loaded_image(42, omero_pixels)]

    register.set_registered_metadata(
        conn, [(42, zarr.storage.LocalStore(path, read_only=True), None, True)],
    )

    conn.getObjects.assert_called_once_with(
        "Image", [42], opts={"load_channels": True})
    for obj, ex, em in zip(logical, [488, 561], [520, 600]):
        assert obj.excitationWave.getValue() == pytest.approx(ex)
        assert obj.emissionWave.getValue() == pytest.approx(em)
        assert obj.excitationWave.getUnit() == UnitsLength.NANOMETER
        assert obj.emissionWave.getUnit() == UnitsLength.NANOMETER
    conn.getUpdateService().saveArray.assert_called_once_with(logical)
    assert {p.relative_to(path): p.read_bytes()
            for p in path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("entry", [
    {}, {"label": "Green"}, {"excitation_wavelength": None},
    {"excitation_wavelength": 0}, {"excitation_wavelength": -1},
    {"excitation_wavelength": True}, {"excitation_wavelength": "unknown"},
    {"excitation_wavelength": float("nan")},
    {"excitation_wavelength": float("inf")},
    {"excitation_wavelength": 488, "excitation_wavelength_unit": "pixels"},
    {"excitation_wavelength": 488, "excitation_wavelength_unit": "unknown"},
])
def test_absent_or_invalid_wavelength_is_not_kept(entry):
    assert not any(register.channel_wavelengths({"channels": [entry]}))


@pytest.mark.parametrize("unit", ["um", "\u00b5m", "\u03bcm", "MICROMETER"])
def test_unit_conversion_preserves_unspecified_channel_metadata(unit):
    pixels, logical = loaded_pixels(2)
    logical[0].emissionWave = LengthI(650, UnitsLength.NANOMETER)
    metadata = {"channels": [
        {"excitation_wavelength": 0.488, "excitation_wavelength_unit": unit},
        {"label": "Unspecified"},
    ]}
    before = deepcopy(metadata)
    changed = register.logical_channels(
        pixels, register.channel_wavelengths(metadata))
    assert logical[0].excitationWave.getValue() == pytest.approx(488)
    assert logical[0].emissionWave.getValue() == 650
    assert logical[1].excitationWave is None
    assert logical[1].emissionWave is None
    assert changed == [logical[0]]
    assert metadata == before


def test_invalid_value_does_not_discard_other_valid_wavelength(caplog):
    pixels, logical = loaded_pixels(1)
    changed = register.logical_channels(
        pixels, register.channel_wavelengths({"channels": [{
            "excitation_wavelength": "not a number",
            "emission_wavelength": 520,
        }]}))
    assert logical[0].excitationWave is None
    assert logical[0].emissionWave.getValue() == 520
    assert "wavelength" in caplog.text.lower()
    assert changed == logical
