"""Zarr registration through omero-cli-zarr, with the BIOMERO additions."""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import zarr
from omero.model import ImageI, LengthI, PixelsI, PlateI
from omero.model.enums import UnitsLength, UnitsTime
from omero.rtypes import rint, rlong
from omero_zarr import zarr_import

from biomero_importer.utils import importer as importer_module
from biomero_importer.utils import register


def write_group(group, attrs, zarr_format):
    if zarr_format == 3:
        group.attrs["ome"] = {"version": "0.5", **attrs}
    else:
        group.attrs.update(attrs)


def image_attrs(**extra):
    attrs = {
        "multiscales": [{
            "axes": [{"name": name} for name in ("t", "c", "z", "y", "x")],
            "datasets": [{"path": "0", "coordinateTransformations": [
                {"type": "scale", "scale": [1, 1, 1, 1, 1]},
            ]}],
        }],
    }
    attrs.update(extra)
    return attrs


def write_image(group, zarr_format, **extra):
    group.create_array("0", data=np.zeros((1, 1, 1, 2, 2), dtype=np.uint8))
    write_group(group, image_attrs(**extra), zarr_format)


def write_plate(path, zarr_format, wells):
    """Write a plate; ``wells`` maps "A/1" to its number of fields."""
    root = zarr.open_group(str(path), mode="w", zarr_format=zarr_format)
    rows = sorted({well.split("/")[0] for well in wells})
    columns = sorted({well.split("/")[1] for well in wells})
    write_group(root, {"plate": {
        "rows": [{"name": row} for row in rows],
        "columns": [{"name": column} for column in columns],
        "wells": [{
            "path": well,
            "rowIndex": rows.index(well.split("/")[0]),
            "columnIndex": columns.index(well.split("/")[1]),
        } for well in wells],
    }}, zarr_format)
    for well, count in wells.items():
        write_group(root.create_group(well), {"well": {
            "images": [{"path": str(field)} for field in range(count)],
        }}, zarr_format)
        for field in range(count):
            write_image(root.create_group(f"{well}/{field}"), zarr_format,
                        name=f"{well}/{field}")
    return root


def test_upstream_functions_keep_the_signatures_we_call():
    """omero-cli-zarr is capped below 0.10; fail early if these move."""
    expected = {
        zarr_import.import_zarr: ["conn", "uri", "kwargs"],
        zarr_import.import_plate: ["conn", "store", "attrs", "kwargs"],
        zarr_import.import_image: [
            "conn", "store", "kwargs", "img_attrs", "image_path"],
        zarr_import.create_image: [
            "conn", "store", "image_attrs", "object_name", "families",
            "models", "kwargs", "image_path"],
        zarr_import.parse_image_metadata: ["store", "img_attrs", "image_path"],
        zarr_import.create_length: ["value_unit"],
    }
    for function, names in expected.items():
        assert list(inspect.signature(function).parameters) == names
    # Upstream returns (sizes, pixels_type, pixel_size).
    store = zarr.storage.MemoryStore()
    write_image(zarr.open_group(store, mode="w", zarr_format=2), 2)
    sizes, pixels_type, _ = zarr_import.parse_image_metadata(
        store, zarr_import.load_attrs(store))
    assert sizes["x"] == 2 and pixels_type == "uint8"


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_image_is_created_by_upstream_without_linking(
        tmp_path, monkeypatch, zarr_format):
    path = tmp_path / "image.ome.zarr"
    write_image(zarr.open_group(str(path), mode="w", zarr_format=zarr_format),
                zarr_format)
    created = ImageI(7, False)
    import_image = MagicMock(return_value=created)
    monkeypatch.setattr(zarr_import, "import_image", import_image)

    objs, attrs, fields = register.register_zarr(
        MagicMock(), str(path), name="title")

    assert objs == [created] and "multiscales" in attrs
    kwargs = import_image.call_args.args[2]
    assert kwargs["uri"] == str(path) and kwargs["name"] == "title"
    assert kwargs["parseuri"] is False
    assert "target" not in kwargs
    assert [(f[0], f[2], f[3]) for f in fields] == [(7, None, True)]


def test_remote_uri_keeps_s3_parsing(monkeypatch):
    import_image = MagicMock(return_value=ImageI(7, False))
    monkeypatch.setattr(register, "open_store", lambda *args: None)
    monkeypatch.setattr(register, "load_attrs", lambda *args: image_attrs())
    monkeypatch.setattr(zarr_import, "import_image", import_image)

    register.register_zarr(MagicMock(), "https://example.org/data/a.zarr")

    assert import_image.call_args.args[2]["parseuri"] is True


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_bioformats2raw_with_ome_xml_returns_model_objects(
        tmp_path, monkeypatch, zarr_format):
    """The gateway wrappers used to break getId().getValue()."""
    path = tmp_path / "b2r.ome.zarr"
    root = zarr.open_group(str(path), mode="w", zarr_format=zarr_format)
    write_group(root, {"bioformats2raw.layout": 3}, zarr_format)
    write_image(root.create_group("0"), zarr_format)
    (path / "OME").mkdir()
    (path / "OME" / "METADATA.ome.xml").write_text("<OME/>")
    response = SimpleNamespace(pixels=[
        SimpleNamespace(image=SimpleNamespace(id=rlong(7)))])
    monkeypatch.setattr(zarr_import, "full_import",
                        MagicMock(return_value=response))
    conn = MagicMock()
    wrapper = conn.getObject.return_value
    wrapper._obj = ImageI(7, True)
    wrapper.name = "METADATA.ome.xml [0]"

    objs, _, fields = register.register_zarr(conn, str(path), name="b2r")

    assert [obj.getId().getValue() for obj in objs] == [7]
    wrapper.setName.assert_called_once_with("b2r [0]")
    # PlaneInfo comes from the OME-XML import; deltaT would duplicate it.
    assert [(f[0], f[2], f[3]) for f in fields] == [(7, "0", False)]


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_bioformats2raw_without_ome_xml_registers_every_series(
        tmp_path, monkeypatch, zarr_format):
    path = tmp_path / "b2r.ome.zarr"
    root = zarr.open_group(str(path), mode="w", zarr_format=zarr_format)
    write_group(root, {"bioformats2raw.layout": 3}, zarr_format)
    for series in ("0", "1"):
        write_image(root.create_group(series), zarr_format)
    created = iter([ImageI(7, False), ImageI(8, False)])

    def import_image(conn, store, kwargs, attrs, image_path):
        zarr_import.load_attrs(store, image_path)  # raises after the last
        return next(created)

    monkeypatch.setattr(zarr_import, "import_image", import_image)

    objs, _, fields = register.register_zarr(MagicMock(), str(path))

    assert [obj.getId().getValue() for obj in objs] == [7, 8]
    assert [(f[0], f[2], f[3]) for f in fields] == [
        (7, "0", True), (8, "1", True)]


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_plate_fields_get_their_metadata(tmp_path, monkeypatch, zarr_format):
    path = tmp_path / "plate.ome.zarr"
    write_plate(path, zarr_format, {"A/1": 2, "B/2": 1})
    import_plate = MagicMock(return_value=PlateI(9, False))
    monkeypatch.setattr(zarr_import, "import_plate", import_plate)
    conn = MagicMock()
    conn.getQueryService().projection.return_value = [
        [rlong(0), rlong(0), rlong(11)], [rlong(0), rlong(0), rlong(12)],
        [rlong(1), rlong(1), rlong(13)],
    ]

    objs, _, fields = register.register_zarr(conn, str(path), name="plate")

    assert [obj.getId().getValue() for obj in objs] == [9]
    assert import_plate.call_args.args[3]["name"] == "plate"
    assert [(f[0], f[2], f[3]) for f in fields] == [
        (11, "A/1/0", True), (12, "A/1/1", True), (13, "B/2/0", True)]


def test_well_with_unexpected_images_is_skipped(tmp_path, caplog):
    path = tmp_path / "plate.ome.zarr"
    write_plate(path, 2, {"A/1": 2})
    store = zarr.storage.LocalStore(str(path), read_only=True)
    conn = MagicMock()
    conn.getQueryService().projection.return_value = [
        [rlong(0), rlong(0), rlong(11)]]

    fields = register.plate_fields(
        conn, store, zarr_import.load_attrs(store), 9)

    assert fields == []
    assert "skipping" in caplog.text


@pytest.mark.parametrize("zarr_format", [2, 3])
def test_label_plate_reads_each_field_from_its_label_store(
        tmp_path, monkeypatch, zarr_format):
    path = tmp_path / "plate.ome.zarr"
    write_plate(path, zarr_format, {"A/1": 1})
    label_path = tmp_path / "cells.zarr"
    label = zarr.open_group(str(label_path), mode="w", zarr_format=zarr_format)
    write_image(label, zarr_format)
    create_image = MagicMock(return_value=(ImageI(21, True), None))
    monkeypatch.setattr(zarr_import, "create_image", create_image)
    monkeypatch.setattr(zarr_import, "load_families", lambda conn: [])
    monkeypatch.setattr(zarr_import, "load_models", lambda conn: [])
    conn = MagicMock()
    conn.getUpdateService().saveAndReturnObject.return_value = PlateI(9, True)

    objs, _, fields = register.register_zarr(
        conn, str(path), name="plate [cells]",
        plate_label_paths={"A/1/0": label_path}, plate_label_name="cells",
    )

    assert [obj.getId().getValue() for obj in objs] == [9]
    store, attrs, name = create_image.call_args.args[1:4]
    assert name == "A/1/0 [cells]"
    assert attrs["omero"]["channels"][0]["label"] == "Labels"
    kwargs = create_image.call_args.args[6]
    assert kwargs["uri"] == str(label_path) and kwargs["parseuri"] is False
    assert [(f[0], f[2], f[3]) for f in fields] == [(21, None, True)]
    assert fields[0][1] is store


def test_label_plate_requires_a_label_for_every_field(tmp_path, monkeypatch):
    path = tmp_path / "plate.ome.zarr"
    write_plate(path, 2, {"A/1": 1})
    monkeypatch.setattr(zarr_import, "load_families", lambda conn: [])
    monkeypatch.setattr(zarr_import, "load_models", lambda conn: [])
    conn = MagicMock()
    conn.getUpdateService().saveAndReturnObject.return_value = PlateI(9, True)

    with pytest.raises(ValueError, match="no mapped label"):
        register.register_zarr(
            conn, str(path), plate_label_paths={}, plate_label_name="cells")


def loaded_image(image_id, size_t=1, size_c=1, size_z=1):
    """An Image as getObjects(..., opts={"load_channels": True}) returns it."""
    pixels = PixelsI(image_id + 100, True)
    pixels.setSizeT(rint(size_t))
    pixels.setSizeC(rint(size_c))
    pixels.setSizeZ(rint(size_z))
    image = MagicMock()
    image.getId.return_value = image_id
    image._obj.getPrimaryPixels.return_value = pixels
    return image


def memory_image(z_unit="micrometer", z_scale=1, delta_t=None,
                 xy_unit=None, xy_scale=1):
    store = zarr.storage.MemoryStore()
    group = zarr.open_group(store, mode="w", zarr_format=2)
    group.create_array("0", data=np.zeros((1, 1, 1, 2, 2), dtype=np.uint8))
    attrs = image_attrs()
    multiscale = attrs["multiscales"][0]
    if z_unit:
        multiscale["axes"][2]["unit"] = z_unit
    if xy_unit:
        multiscale["axes"][3]["unit"] = multiscale["axes"][4]["unit"] = xy_unit
    multiscale["datasets"][0]["coordinateTransformations"] = [
        {"type": "scale", "scale": [1, 1, z_scale, xy_scale, xy_scale]}]
    if delta_t is not None:
        multiscale["metadata"] = {"deltaT": delta_t}
    group.attrs.update(attrs)
    return store


def test_plane_delta_t_is_saved_for_every_plane():
    conn = MagicMock()
    conn.getObjects.return_value = [loaded_image(42, size_t=3, size_z=2)]

    register.set_registered_metadata(
        conn, [(42, memory_image(delta_t=[0, 1.5]), None, True)])

    planes = conn.getUpdateService().saveArray.call_args.args[0]
    assert [p.deltaT.getValue() for p in planes] == [0, 0, 1.5, 1.5, 0, 0]
    assert {p.deltaT.getUnit() for p in planes} == {UnitsTime.SECOND}
    assert {p.pixels.id.val for p in planes} == {142}


def test_plane_times_are_skipped_for_images_with_ome_xml_planes():
    conn = MagicMock()

    register.set_registered_metadata(
        conn, [(42, memory_image(delta_t=[0, 1.5]), None, False)])

    conn.getObjects.assert_not_called()


def scaled_attrs(scale, units):
    attrs = image_attrs()
    multiscale = attrs["multiscales"][0]
    for axis in multiscale["axes"]:
        if axis["name"] in units:
            axis["unit"] = units[axis["name"]]
    multiscale["datasets"][0]["coordinateTransformations"][0]["scale"] = scale
    return attrs


def test_pixel_sizes_match_what_upstream_parses():
    attrs = scaled_attrs([1, 1, 2, 0.5, 0.25],
                         {"x": "micrometer", "y": "micrometer"})
    store = zarr.storage.MemoryStore()
    group = zarr.open_group(store, mode="w", zarr_format=2)
    group.create_array("0", data=np.zeros((1, 1, 1, 2, 2), dtype=np.uint8))
    group.attrs.update(attrs)
    _, _, parsed = zarr_import.parse_image_metadata(store, attrs)

    sizes = register.pixel_sizes(attrs)

    assert set(sizes) == set(parsed) == {"x", "y", "z"}
    # Upstream's values, except an empty Z for a unitless scale of 1.
    for axis, value_unit in parsed.items():
        expected = zarr_import.create_length(value_unit)
        assert (sizes[axis].getValue(), sizes[axis].getUnit()) == (
            expected.getValue(), expected.getUnit())
    assert sizes["z"].getUnit() == UnitsLength.PIXEL


def stored_pixels(image_id, x=None, z=None):
    pixels = PixelsI(image_id + 100, True)
    pixels.setImage(ImageI(image_id, False))
    if x is not None:
        pixels.setPhysicalSizeX(LengthI(x, UnitsLength.MICROMETER))
        pixels.setPhysicalSizeY(LengthI(x, UnitsLength.MICROMETER))
    if z is not None:
        pixels.setPhysicalSizeZ(LengthI(*z))
    return pixels


def test_pixel_sizes_lost_by_upstream_are_saved():
    """omero-cli-zarr 0.9.0 drops them without omero rendering metadata."""
    conn = MagicMock()
    stored = stored_pixels(42, z=(1, UnitsLength.MICROMETER))
    conn.getQueryService().findAllByQuery.return_value = [stored]

    register.set_registered_metadata(
        conn, [(42, memory_image(xy_unit="micrometer", xy_scale=0.65),
                None, True)])

    query = conn.getQueryService().findAllByQuery.call_args.args
    assert [v.val for v in query[1].map["ids"].val] == [42]
    conn.getUpdateService().saveArray.assert_called_once_with([stored])
    x = stored.getPhysicalSizeX()
    assert (x.getValue(), x.getUnit()) == (0.65, UnitsLength.MICROMETER)
    assert stored.getPhysicalSizeY().getValue() == 0.65
    conn.getObjects.assert_not_called()


def test_pixel_sizes_already_stored_are_not_saved_again():
    conn = MagicMock()
    conn.getQueryService().findAllByQuery.return_value = [
        stored_pixels(42, x=0.65, z=(1, UnitsLength.MICROMETER))]

    register.set_registered_metadata(
        conn, [(42, memory_image(xy_unit="micrometer", xy_scale=0.65),
                None, True)])

    conn.getUpdateService().saveArray.assert_not_called()


def test_metadata_without_wavelengths_or_times_does_not_load_the_image():
    conn = MagicMock()

    register.set_registered_metadata(conn, [(42, memory_image(), None, True)])

    conn.getObjects.assert_not_called()


@pytest.mark.parametrize("unit, scale, expected", [
    (None, 1, None),
    ("micrometer", 1, (1, UnitsLength.MICROMETER)),
    (None, 2.5, (2.5, UnitsLength.PIXEL)),
])
def test_unitless_default_z_size_is_left_empty(unit, scale, expected):
    """omero-cli-zarr stores "1 pixel"; BIOMERO leaves Z unset, as main did."""
    conn = MagicMock()
    stored = stored_pixels(42, x=0.65, z=(1, UnitsLength.PIXEL))
    conn.getQueryService().findAllByQuery.return_value = [stored]

    register.set_registered_metadata(conn, [(42, memory_image(
        z_unit=unit, z_scale=scale, xy_unit="micrometer", xy_scale=0.65),
        None, True)])

    z = stored.getPhysicalSizeZ()
    assert (z if z is None else (z.getValue(), z.getUnit())) == expected
    if expected == (1, UnitsLength.PIXEL):
        conn.getUpdateService().saveArray.assert_not_called()
    else:
        conn.getUpdateService().saveArray.assert_called_once_with([stored])


def test_metadata_is_loaded_and_saved_in_batches(monkeypatch, caplog):
    monkeypatch.setattr(register, "BATCH_SIZE", 2)
    store = memory_image(delta_t=[0])
    conn = MagicMock()
    conn.getObjects.side_effect = lambda kind, ids, opts: [
        loaded_image(image_id) for image_id in ids if image_id != 5]

    register.set_registered_metadata(
        conn, [(image_id, store, None, True) for image_id in range(1, 6)])

    assert [c.args[1] for c in conn.getObjects.call_args_list] == [
        [1, 2], [3, 4], [5]]
    assert [len(c.args[0]) for c in
            conn.getUpdateService().saveArray.call_args_list] == [2, 2]
    assert "Images [5] not found" in caplog.text


@pytest.mark.parametrize("value, expected", [
    (None, True), ("true", True), ("TRUE", True), ("1", True), ("yes", True),
    ("false", False), ("False", False), ("0", False), ("no", False),
    ("off", False), ("", True), ("unknown", True),
])
def test_use_register_zarr_reads_boolean_values(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("USE_REGISTER_ZARR", raising=False)
    else:
        monkeypatch.setenv("USE_REGISTER_ZARR", value)
    assert importer_module.use_register_zarr({}) is expected


@pytest.mark.parametrize("setting", [False, "false"])
def test_use_register_zarr_setting_can_turn_it_off(monkeypatch, setting):
    monkeypatch.delenv("USE_REGISTER_ZARR", raising=False)
    assert importer_module.use_register_zarr(
        {"use_register_zarr": setting}) is False


def test_use_register_zarr_environment_overrides_the_setting(monkeypatch):
    monkeypatch.setenv("USE_REGISTER_ZARR", "on")
    assert importer_module.use_register_zarr(
        {"use_register_zarr": False}) is True


def test_import_zarr_returns_ids_and_links_to_the_target(monkeypatch):
    for name in ("HOST", "PASSWORD", "USER", "PORT"):
        monkeypatch.setenv("OMERO_" + name, "test")
    monkeypatch.setattr(importer_module, "SHALLOW_ZARR_ENABLED", False)
    importer = importer_module.DataPackageImporter({}, {"UUID": "order"})
    images = [ImageI(7, False), ImageI(8, False)]
    fields = [(7, None, None, True), (8, None, None, True)]
    monkeypatch.setattr(register, "register_zarr",
                        MagicMock(return_value=(images, {}, fields)))
    metadata = MagicMock()
    monkeypatch.setattr(register, "set_registered_metadata", metadata)
    link = MagicMock()
    monkeypatch.setattr(register, "link_to_target", link)
    conn = MagicMock()

    ids, is_plate = importer.import_zarr(conn, uri="/data/a.zarr", target=5)

    assert ids == [7, 8] and is_plate is False
    assert [c.kwargs["target"] for c in link.call_args_list] == ["5", "5"]
    assert [c.args[1] for c in link.call_args_list] == images
    metadata.assert_called_once_with(conn, fields)

    metadata.side_effect = RuntimeError("channel save failed")
    with pytest.raises(importer_module.ZarrMetadataError) as raised:
        importer.import_zarr(conn, uri="/data/a.zarr", target=5)
    assert (raised.value.image_ids, raised.value.is_plate) == ([7, 8], False)
    assert "channel save failed" in str(raised.value)


def test_label_plate_links_fields_to_acquisitions_and_skips_repeated_wells(
        tmp_path, monkeypatch):
    path = tmp_path / "plate.ome.zarr"
    root = write_plate(path, 2, {"A/1": 2})
    attrs = dict(root.attrs)
    attrs["plate"]["wells"].append(dict(attrs["plate"]["wells"][0]))
    attrs["plate"]["acquisitions"] = [{"id": 5}, {"id": 6}]
    root.attrs.update(attrs)
    well = root["A/1"]
    well.attrs.update({"well": {"images": [
        {"path": "0", "acquisition": 6}, {"path": "1", "acquisition": 99}]}})
    labels = {}
    for field in ("0", "1"):
        labels[f"A/1/{field}"] = tmp_path / f"cells{field}.zarr"
        write_image(zarr.open_group(str(labels[f"A/1/{field}"]), mode="w",
                                    zarr_format=2), 2)
    image_ids = iter(range(21, 30))
    monkeypatch.setattr(zarr_import, "create_image", lambda *args: (
        ImageI(next(image_ids), True), None))
    monkeypatch.setattr(zarr_import, "load_families", lambda conn: [])
    monkeypatch.setattr(zarr_import, "load_models", lambda conn: [])
    conn = MagicMock()
    update = conn.getUpdateService()
    update.saveAndReturnObject.return_value = PlateI(9, True)
    conn.getObject.return_value.listPlateAcquisitions.return_value = [
        SimpleNamespace(id=50), SimpleNamespace(id=60)]

    register.register_zarr(conn, str(path), plate_label_paths=labels,
                           plate_label_name="cells")

    update.saveObject.assert_called_once()  # the repeated well is skipped
    samples = update.saveObject.call_args.args[0].copyWellSamples()
    assert [s.image.id.val for s in samples] == [21, 22]
    assert samples[0].plateAcquisition.id.val == 60
    assert samples[1].plateAcquisition is None


def test_plate_sent_to_a_dataset_goes_to_the_screen_of_that_name():
    conn = MagicMock()
    dataset = MagicMock()
    dataset.getName.return_value = "Results"
    screen = MagicMock()
    screen.getId.return_value = 77

    def get_object(kind, *args, attributes=None):
        if kind == "Screen" and attributes == {"name": "Results"}:
            return screen
        if kind == "Dataset" and attributes == {"id": 5}:
            return dataset
        return None

    conn.getObject.side_effect = get_object

    assert register.link_to_target(conn, PlateI(9, False), target="5")

    link = conn.getUpdateService().saveObject.call_args.args[0]
    assert (link.parent.id.val, link.child.id.val) == (77, 9)


def test_missing_target_is_logged_and_not_linked(caplog):
    conn = MagicMock()
    conn.getObject.return_value = None

    assert not register.link_to_target(conn, ImageI(7, False),
                                       target="Dataset:5")

    conn.getUpdateService().saveObject.assert_not_called()
    assert "Image 7 is not linked" in caplog.text
