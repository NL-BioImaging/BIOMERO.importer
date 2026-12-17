"""Zarr registration through omero-cli-zarr, with the BIOMERO additions."""

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import zarr
from omero.model import ImageI, PlateI
from omero.model.enums import UnitsTime
from omero.rtypes import rlong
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
    assert [(image_id, path) for image_id, _, path in fields] == [(7, None)]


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
    assert [(image_id, path) for image_id, _, path in fields] == [(7, "0")]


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
    assert [(image_id, path) for image_id, _, path in fields] == [
        (7, "0"), (8, "1")]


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
    assert [(image_id, path) for image_id, _, path in fields] == [
        (11, "A/1/0"), (12, "A/1/1"), (13, "B/2/0")]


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
    assert [(image_id, path) for image_id, _, path in fields] == [
        (21, None)]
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


def test_plane_delta_t_is_saved_for_every_plane(tmp_path):
    path = tmp_path / "timelapse.ome.zarr"
    attrs = image_attrs()
    attrs["multiscales"][0]["metadata"] = {"deltaT": [0, 1.5]}
    group = zarr.open_group(str(path), mode="w", zarr_format=2)
    group.create_array("0", data=np.zeros((1, 1, 1, 2, 2), dtype=np.uint8))
    group.attrs.update(attrs)
    attrs["multiscales"][0]["axes"][2]["unit"] = "micrometer"
    group.attrs.update(attrs)
    conn = MagicMock()
    image = MagicMock()
    conn.getObjects.return_value = [image]
    image.getId.return_value = 42
    image.getSizeT.return_value = 3
    image.getSizeC.return_value = 1
    image.getSizeZ.return_value = 2
    image.getPrimaryPixels().getId.return_value = 43

    register.set_image_metadata(
        conn, zarr.storage.LocalStore(str(path), read_only=True), 42)

    saved = conn.getUpdateService().saveArray.call_args_list
    assert len(saved) == 1
    planes = saved[0].args[0]
    assert [p.deltaT.getValue() for p in planes] == [0, 0, 1.5, 1.5, 0, 0]
    assert {p.deltaT.getUnit() for p in planes} == {UnitsTime.SECOND}
    assert {p.pixels.id.val for p in planes} == {43}


def test_metadata_without_wavelengths_or_times_does_not_load_the_image():
    store = zarr.storage.MemoryStore()
    write_image(zarr.open_group(store, mode="w", zarr_format=2), 2)
    attrs = image_attrs()
    attrs["multiscales"][0]["axes"][2]["unit"] = "micrometer"
    zarr.open_group(store, mode="a", zarr_format=2).attrs.update(attrs)
    conn = MagicMock()

    register.set_image_metadata(conn, store, 42)

    conn.getObjects.assert_not_called()


@pytest.mark.parametrize("unit, scale, cleared", [
    (None, 1, True), ("micrometer", 1, False), (None, 2.5, False),
])
def test_unitless_default_z_size_is_left_empty(unit, scale, cleared):
    """omero-cli-zarr stores "1 pixel"; BIOMERO leaves Z unset."""
    store = zarr.storage.MemoryStore()
    write_image(zarr.open_group(store, mode="w", zarr_format=2), 2)
    attrs = image_attrs()
    if unit:
        attrs["multiscales"][0]["axes"][2]["unit"] = unit
    attrs["multiscales"][0]["datasets"][0]["coordinateTransformations"] = [
        {"type": "scale", "scale": [1, 1, scale, 1, 1]}]
    zarr.open_group(store, mode="a", zarr_format=2).attrs.update(attrs)
    conn = MagicMock()
    image = MagicMock()
    image.getId.return_value = 42
    conn.getObjects.return_value = [image]

    register.set_image_metadata(conn, store, 42)

    pixels = image.getPrimaryPixels()._obj
    if cleared:
        pixels.setPhysicalSizeZ.assert_called_once_with(None)
        conn.getUpdateService().saveArray.assert_called_once_with([pixels])
    else:
        conn.getObjects.assert_not_called()


def test_metadata_is_loaded_and_saved_in_batches(monkeypatch):
    monkeypatch.setattr(register, "BATCH_SIZE", 2)
    store = zarr.storage.MemoryStore()
    write_image(zarr.open_group(store, mode="w", zarr_format=2), 2)
    conn = MagicMock()

    def get_objects(kind, ids):
        images = []
        for image_id in ids:
            image = MagicMock()
            image.getId.return_value = image_id
            images.append(image)
        return images

    conn.getObjects.side_effect = get_objects

    register.set_registered_metadata(
        conn, [(image_id, store, None) for image_id in range(1, 6)])

    assert [c.args[1] for c in conn.getObjects.call_args_list] == [
        [1, 2], [3, 4], [5]]
    assert [len(c.args[0]) for c in
            conn.getUpdateService().saveArray.call_args_list] == [2, 2, 1]


@pytest.mark.parametrize("value, expected", [
    (None, True), ("true", True), ("TRUE", True), ("1", True), ("yes", True),
    ("false", False), ("False", False), ("0", False), ("no", False),
    ("off", False), ("", False), ("unknown", True),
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


def test_import_zarr_returns_ids_and_links_to_the_target(monkeypatch):
    for name in ("HOST", "PASSWORD", "USER", "PORT"):
        monkeypatch.setenv("OMERO_" + name, "test")
    monkeypatch.setattr(importer_module, "SHALLOW_ZARR_ENABLED", False)
    importer = importer_module.DataPackageImporter({}, {"UUID": "order"})
    images = [ImageI(7, False), ImageI(8, False)]
    fields = [(7, None, None), (8, None, None)]
    monkeypatch.setattr(register, "register_zarr",
                        MagicMock(return_value=(images, {}, fields)))
    link = MagicMock()
    monkeypatch.setattr(register, "link_to_target", link)
    conn = MagicMock()

    ids, is_plate = importer.import_zarr(conn, uri="/data/a.zarr", target=5)

    assert ids == [7, 8] and is_plate is False
    assert [c.args[0].target for c in link.call_args_list] == ["5", "5"]
    assert [c.args[2] for c in link.call_args_list] == images
    assert importer._zarr_metadata == fields
    metadata = MagicMock()
    monkeypatch.setattr(register, "set_registered_metadata", metadata)
    importer.set_zarr_metadata(conn)
    metadata.assert_called_once_with(conn, fields)
    assert importer._zarr_metadata == []
