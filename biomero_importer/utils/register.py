#!/usr/bin/env python
# -*- coding: utf-8 -*-

#
# Copyright (C) 2025 University of Dundee & Open Microscopy Environment.
# Copyright (C) 2026 NL-BioImaging.
# All rights reserved.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.

"""Register OME-Zarr stores in OMERO in place.

omero-cli-zarr (``omero_zarr.zarr_import``) creates the Images and Plates and
records each Zarr location in ``ExternalInfo``. This module adds only what
BIOMERO needs on top of it:

- display defaults for label images;
- Plates whose fields are backed by label stores (shallow label results);
- linking, with a Dataset-to-Screen fallback for Plates;
- channel wavelengths and PlaneInfo ``deltaT``.
"""

from copy import deepcopy
from typing import Any, Mapping, Optional
from itertools import product
from math import isfinite
from urllib.parse import urlsplit
import logging

import omero
import zarr
from omero.model import LengthI, TimeI
from omero.model.enums import UnitsLength, UnitsTime
from omero.rtypes import rint, rstring
from omero.sys import ParametersI

try:
    from omero_zarr import zarr_import
except ImportError as error:  # depends on the installed extras
    raise ImportError(
        "Zarr registration needs omero-cli-zarr: install "
        "'biomero-importer[zarr-import]'."
    ) from error

logger = logging.getLogger(__name__)

load_attrs = zarr_import.load_attrs


def open_store(uri: str, endpoint: Optional[str] = None,
               nosignrequest: bool = False) -> zarr.storage.StoreLike:
    """Open a Zarr store read-only.

    Args:
        uri (str): Local path, or a URL with a scheme (``s3://``, ``https://``).
        endpoint (str): S3 endpoint for remote stores.
        nosignrequest (bool): Read remote stores anonymously.

    Returns:
        zarr.storage.StoreLike: The opened store.
    """
    if "://" not in uri:
        return zarr.storage.LocalStore(uri, read_only=True)
    storage_options = {}
    if nosignrequest:
        storage_options["anon"] = True
    if endpoint:
        storage_options["client_kwargs"] = {"endpoint_url": endpoint}
    return zarr.storage.FsspecStore.from_url(
        uri, read_only=True, storage_options=storage_options,
    )


def register_zarr(conn, uri: str, name: Optional[str] = None,
                  endpoint: Optional[str] = None, nosignrequest: bool = False,
                  plate_label_paths: Optional[Mapping[str, Any]] = None,
                  plate_label_name: Optional[str] = None) -> tuple:
    """Create the OMERO Images or Plate for one OME-Zarr store.

    Args:
        conn: Connection of the user who owns the new objects.
        uri (str): Local path or remote URL of the store.
        name (str): Name for the new Image or Plate.
        endpoint (str): S3 endpoint for remote stores.
        nosignrequest (bool): Read remote stores anonymously.
        plate_label_paths (dict): For a Plate backed by label stores, the
            label store of each field, keyed by ``<row>/<column>/<field>``.
        plate_label_name (str): Name of that label; set for label Plates.

    Returns:
        tuple[list, dict]: The new ``omero.model`` Images or Plate, not yet
        linked to a container, and the root attributes of the store.
    """
    uri = str(uri)
    zarr_import.validate_endpoint(endpoint)
    kwargs = {
        "name": name,
        "endpoint": endpoint,
        "nosignrequest": nosignrequest,
        # Remote locations are stored as s3:// with their endpoint, as before.
        "parseuri": "://" in uri,
    }
    store = open_store(uri, endpoint, nosignrequest)
    attrs = load_attrs(store)
    if "plate" in attrs:
        if plate_label_name is not None:
            logger.info(f"Registering {uri} as a Plate backed by "
                        f"{plate_label_name!r} label stores")
            plate, fields = register_label_plate(
                conn, store, attrs, {**kwargs, "uri": uri},
                plate_label_paths or {}, plate_label_name,
            )
        else:
            logger.info(f"Registering {uri} as a Plate")
            plate = zarr_import.import_plate(
                conn, store, attrs, {**kwargs, "uri": uri},
            )
            fields = plate_fields(conn, store, attrs, plate.getId().getValue())
        for image_id, field_store, image_path in fields:
            set_image_metadata(conn, field_store, image_id, image_path)
        logger.info(f"Registered Plate {plate.getId().getValue()} "
                    f"with {len(fields)} field Images")
        return [plate], attrs

    # Images imported from OME/METADATA.ome.xml already have PlaneInfo.
    plane_times = True
    if attrs.get("bioformats2raw.layout") == 3:
        plane_times = zarr_import.get_omexml_bytes(store) is None
        logger.info(f"Registering {uri} as bioformats2raw series "
                    f"({'without' if plane_times else 'with'} OME-XML)")
        images = zarr_import.import_zarr(conn, uri, **kwargs)
        paths = [str(series) for series in range(len(images))]
    else:
        image_attrs = with_label_display(store, attrs, uri)
        logger.info(f"Registering {uri} as "
                    f"{'a label' if image_attrs is not attrs else 'an'} Image")
        images = [zarr_import.import_image(
            conn, store, {**kwargs, "uri": uri}, image_attrs,
        )]
        paths = [None]
    for image, image_path in zip(images, paths):
        set_image_metadata(conn, store, image.getId().getValue(), image_path,
                           plane_times=plane_times)
    logger.info(f"Registered Image IDs "
                f"{[image.getId().getValue() for image in images]}")
    return images, attrs


def _well_samples(store: zarr.storage.StoreLike, plate_attrs: dict):
    """Yield each well once, in the order omero-cli-zarr creates them.

    Args:
        store (zarr.storage.StoreLike): The Plate store.
        plate_attrs (dict): The ``plate`` attributes of its root.

    Yields:
        tuple[dict, list]: The well entry and its field entries.
    """
    seen = set()
    for well in plate_attrs["wells"]:
        if well["path"] in seen:
            continue
        seen.add(well["path"])
        samples = load_attrs(store, well["path"])["well"]["images"]
        yield well, samples


def plate_fields(conn, store: zarr.storage.StoreLike, attrs: dict,
                 plate_id: int) -> list:
    """Pair each field Image of a new Plate with its Zarr image path.

    omero-cli-zarr creates the field Images of a well in the order the well
    lists them, so their IDs ascend in that order. This also holds for remote
    stores and needs no ``ExternalInfo`` query.

    Args:
        conn: Connection to OMERO.
        store (zarr.storage.StoreLike): The Plate store.
        attrs (dict): Root attributes of the store.
        plate_id (int): ID of the new Plate.

    Returns:
        list: ``(image_id, store, image_path)`` per field; wells whose Image
        count does not match the Zarr are left out with a warning.
    """
    rows = conn.getQueryService().projection(
        "select ws.well.row, ws.well.column, ws.image.id from WellSample ws "
        "where ws.well.plate.id = :pid order by ws.image.id",
        ParametersI().addLong("pid", plate_id),
    )
    images = {}
    for row, column, image_id in rows:
        images.setdefault((row.val, column.val), []).append(image_id.val)
    fields = []
    for well, samples in _well_samples(store, attrs["plate"]):
        ids = images.get((well["rowIndex"], well["columnIndex"]), [])
        if len(ids) != len(samples):
            logger.warning(
                f"Plate {plate_id} well {well['path']} has {len(ids)} Images "
                f"for {len(samples)} Zarr fields; skipping its channel and "
                f"time metadata"
            )
            continue
        for image_id, sample in zip(ids, samples):
            fields.append(
                (image_id, store, f"{well['path']}/{sample['path']}"))
    return fields


def register_label_plate(conn, store: zarr.storage.StoreLike, attrs: dict,
                         kwargs: dict, label_paths: Mapping[str, Any],
                         label_name: str) -> tuple:
    """Create a Plate whose field pixels come from one label store each.

    omero-cli-zarr reads every field from the Plate store; shallow label
    results keep each field's label in its own store, so this loop reuses
    its building blocks with a store per field.

    Args:
        conn: Connection of the user who owns the new objects.
        store (zarr.storage.StoreLike): The Plate store, for the layout and
            the field names.
        attrs (dict): Root attributes of the Plate store.
        kwargs (dict): omero-cli-zarr options, including ``uri`` and ``name``.
        label_paths (Mapping): Label store path per ``<row>/<column>/<field>``.
        label_name (str): Name of the label, appended to each field name.

    Returns:
        tuple: The saved Plate and ``(image_id, store, None)`` per field.

    Raises:
        ValueError: A field has no label store.
    """
    plate_attrs = attrs["plate"]
    object_name = (
        kwargs.get("name") or plate_attrs.get("name")
        or kwargs["uri"].rstrip("/").split("/")[-1].split(".")[0]
    )
    update_service = conn.getUpdateService()
    families = zarr_import.load_families(conn)
    models = zarr_import.load_models(conn)

    plate = omero.model.PlateI()
    plate.name = rstring(object_name)
    plate.columnNamingConvention = rstring(
        zarr_import.determine_naming(plate_attrs["columns"]))
    plate.rowNamingConvention = rstring(
        zarr_import.determine_naming(plate_attrs["rows"]))
    plate.rows = rint(len(plate_attrs["rows"]))
    plate.columns = rint(len(plate_attrs["columns"]))
    acquisitions = plate_attrs.get("acquisitions") or []
    if len(acquisitions) > 1:
        for acquisition in acquisitions:
            plate.addPlateAcquisition(
                zarr_import.create_plate_acquisition(acquisition))
    plate = update_service.saveAndReturnObject(plate)
    plate_acquisitions = {}
    if len(acquisitions) > 1:
        saved = conn.getObject("Plate", plate.id.val).listPlateAcquisitions()
        plate_acquisitions = {
            acquisition["id"]: pa.id
            for acquisition, pa in zip(acquisitions, saved)
        }

    fields = []
    for well_attrs, samples in _well_samples(store, plate_attrs):
        well = omero.model.WellI()
        well.plate = omero.model.PlateI(plate.getId(), False)
        well.column = rint(well_attrs["columnIndex"])
        well.row = rint(well_attrs["rowIndex"])
        images, rnd_defs, label_stores = [], [], []
        for sample in samples:
            image_path = f"{well_attrs['path']}/{sample['path']}"
            label_path = label_paths.get(image_path)
            if label_path is None:
                raise ValueError(
                    f"Plate image {image_path} has no mapped label "
                    f"source for {label_name!r}"
                )
            image_name = load_attrs(store, image_path).get("name", image_path)
            label_store = zarr.storage.LocalStore(
                str(label_path), read_only=True)
            label_attrs = with_label_display(
                label_store, load_attrs(label_store), str(label_path),
                is_label=True,
            )
            image, rnd_def = zarr_import.create_image(
                conn, label_store, label_attrs, f"{image_name} [{label_name}]",
                families, models,
                {**kwargs, "uri": str(label_path), "parseuri": False},
            )
            images.append(image)
            label_stores.append(label_store)
            if rnd_def is not None:
                rnd_defs.append(rnd_def)
            well_sample = omero.model.WellSampleI()
            pa_id = plate_acquisitions.get(sample.get("acquisition"))
            if pa_id is not None:
                well_sample.plateAcquisition = omero.model.PlateAcquisitionI(
                    pa_id, False)
            well_sample.image = omero.model.ImageI(image.id.val, False)
            well_sample.well = well
            well.addWellSample(well_sample)
        update_service.saveObject(well)
        update_service.saveAndReturnArray(images)
        if rnd_defs:
            update_service.saveAndReturnIds(rnd_defs)
        fields.extend((image.id.val, label_store, None)
                      for image, label_store in zip(images, label_stores))
    return plate, fields


def _is_label_uri(uri: str) -> bool:
    """Whether the URI points into the ``labels`` group of an OME-Zarr."""
    parts = urlsplit(str(uri).replace("\\", "/")).path.split("/")
    return any(
        part.endswith(".zarr") and "labels" in parts[index + 1:-1]
        for index, part in enumerate(parts)
    )


def with_label_display(store: zarr.storage.StoreLike, attrs: dict, uri: str,
                       image_path: Optional[str] = None,
                       is_label: bool = False) -> dict:
    """Return ``attrs`` with label display defaults when it is a label.

    Args:
        store (zarr.storage.StoreLike): Store holding the image.
        attrs (dict): Attributes of the image group.
        uri (str): Location of the store, to recognise ``labels`` paths.
        image_path (str): Path of the image group inside the store.
        is_label (bool): Treat the image as a label regardless of its path.

    Returns:
        dict: ``attrs`` itself for other images; otherwise a completed copy.
    """
    parts = (image_path or "").strip("/").split("/")
    if not (is_label or _is_label_uri(uri) or "image-label" in attrs
            or "labels" in parts[:-1]):
        return attrs
    sizes, _, _ = zarr_import.parse_image_metadata(store, attrs, image_path)
    return label_rendering_metadata(
        store, attrs, image_path, channel_count=sizes.get("c", 1),
        is_label=True,
    )


def load_array(store, path=None):
    return zarr.open(store=store, mode="r", path=path)


def _valid_label_window(window):
    if not isinstance(window, dict):
        return False
    try:
        start, end = float(window["start"]), float(window["end"])
        return isfinite(start) and isfinite(end) and start < end
    except (KeyError, TypeError, ValueError):
        return False


def _label_channel_range(array, channel_axis, channel):
    """Read one storage chunk at a time; never assemble a full label plane."""
    starts = [
        range(0, size, chunk) if axis != channel_axis else (channel,)
        for axis, (size, chunk) in enumerate(zip(array.shape, array.chunks))
    ]
    low, high = 0, 1  # Background stays black, including all-zero masks.
    for offset in product(*starts):
        selection = tuple(
            slice(start, min(size, start + (1 if axis == channel_axis else chunk)))
            for axis, (start, size, chunk) in enumerate(
                zip(offset, array.shape, array.chunks)
            )
        )
        pixels = array[selection]
        if pixels.size:
            low = min(low, int(pixels.min()))
            high = max(high, int(pixels.max()))
    return {"start": low, "end": high}


def label_rendering_metadata(store, image_attrs, image_path=None,
                             channel_count=None, is_label=False):
    """Fill label display defaults in memory, without editing the backing Zarr."""
    relative_parts = (image_path or "").strip("/").split("/")
    if not (is_label or "image-label" in image_attrs
            or "labels" in relative_parts[:-1]):
        return image_attrs
    attrs = deepcopy(image_attrs)
    info = attrs.get("omero")
    if not isinstance(info, dict):
        info = {}
        attrs["omero"] = info
    channels = info.get("channels")
    if not isinstance(channels, list):
        channels = []
    channels = [entry if isinstance(entry, dict) else {} for entry in channels]

    # Complete display metadata avoids opening or scanning pixel data.
    complete = (
        bool(channels)
        and (channel_count is None or len(channels) == channel_count)
        and all(_valid_label_window(entry.get("window")) for entry in channels)
    )
    if not complete:
        multiscale = attrs["multiscales"][0]
        array_path = multiscale["datasets"][0]["path"]
        if image_path is not None:
            array_path = image_path.rstrip("/") + "/" + array_path
        array = load_array(store, array_path)
        axes = [
            axis if isinstance(axis, str) else axis["name"]
            for axis in multiscale["axes"]
        ]
        channel_axis = axes.index("c") if "c" in axes else None
        count = array.shape[channel_axis] if channel_axis is not None else 1
        channels = (channels + [{} for _ in range(count)])[:count]
        for index, entry in enumerate(channels):
            if not _valid_label_window(entry.get("window")):
                entry["window"] = _label_channel_range(array, channel_axis, index)
    for index, entry in enumerate(channels):
        entry.setdefault("label", "Labels" if len(channels) == 1
                         else f"Labels {index + 1}")
        entry.setdefault("active", True)
        entry.setdefault("color", "FFFFFF")
    info["channels"] = channels
    return attrs


def set_image_metadata(conn, store: zarr.storage.StoreLike, image_id: int,
                       image_path: Optional[str] = None,
                       plane_times: bool = True) -> None:
    """Save the pixel sizes, wavelengths and plane times omero-cli-zarr omits.

    Args:
        conn: Connection to OMERO.
        store (zarr.storage.StoreLike): Store holding the image.
        image_id (int): ID of the new Image.
        image_path (str): Path of the image group inside the store.
        plane_times (bool): Also save ``deltaT``; off for Images that got
            PlaneInfo from OME-XML.
    """
    attrs = load_attrs(store, image_path)
    save_pixel_sizes(conn, image_id, pixel_sizes(attrs))
    omero_info = attrs.get("omero")
    wavelengths = (
        channel_wavelengths(omero_info) if isinstance(omero_info, dict) else []
    )
    multiscales = attrs.get("multiscales") or [{}]
    delta_ts = multiscales[0].get("metadata", {}).get("deltaT", [])
    if not plane_times:
        delta_ts = []
    if not (any(wavelengths) or delta_ts):
        return
    image = conn.getObject("Image", image_id)
    if any(wavelengths):
        save_channel_wavelengths(conn, image, wavelengths)
    if delta_ts:
        set_plane_delta_t(conn, image, delta_ts)


def pixel_sizes(attrs: dict) -> dict:
    """Return the physical sizes omero-cli-zarr sets from the Zarr scale.

    The same values as upstream's ``parse_image_metadata`` and
    ``set_pixel_size``, read from the attributes without opening the array.

    Args:
        attrs (dict): Attributes of the image group.

    Returns:
        dict: ``LengthI`` per axis, for the axes ``x``, ``y`` and ``z`` the
        scale gives.
    """
    multiscale = (attrs.get("multiscales") or [{}])[0]
    axes = multiscale.get("axes") or []
    datasets = multiscale.get("datasets") or [{}]
    for transform in datasets[0].get("coordinateTransformations", []):
        if transform.get("type") == "scale":
            return {
                axis["name"]: zarr_import.create_length(
                    (value, axis.get("unit", "")))
                for axis, value in zip(axes, transform.get("scale", []))
                if isinstance(axis, dict) and axis.get("name") in ("x", "y", "z")
            }
    return {}


def _same_length(stored, wanted) -> bool:
    if stored is None or wanted is None:
        return stored is wanted
    return (stored.getValue() == wanted.getValue()
            and stored.getUnit() == wanted.getUnit())


def save_pixel_sizes(conn, image_id: int, sizes: dict) -> bool:
    """Save physical sizes that differ from the stored ones.

    omero-cli-zarr 0.9.0 sets the sizes on an Image object it then does not
    save when the Zarr has no ``omero`` rendering metadata, so they are lost.

    Args:
        conn: Connection to OMERO.
        image_id (int): ID of the Image.
        sizes (dict): ``LengthI`` or None per axis ``x``, ``y`` and ``z``.

    Returns:
        bool: Whether the Pixels were saved.
    """
    if not sizes:
        return False
    pixels = conn.getQueryService().findByQuery(
        "select p from Pixels p where p.image.id = :id",
        ParametersI().addId(image_id))
    changed = False
    for axis, size in sizes.items():
        name = "PhysicalSize" + axis.upper()
        if not _same_length(getattr(pixels, "get" + name)(), size):
            getattr(pixels, "set" + name)(size)
            changed = True
    if changed:
        conn.getUpdateService().saveObject(pixels)
    return changed


def set_plane_delta_t(conn, image, delta_ts: list) -> None:
    """Save PlaneInfo with ``deltaT`` in seconds for every plane.

    Args:
        conn: Connection to OMERO.
        image (ImageWrapper): The Image.
        delta_ts (list): Seconds per time point; missing ones get 0.
    """
    pixels_id = image.getPrimaryPixels().getId()
    plane_infos = []
    for the_t in range(image.getSizeT()):
        d_t = delta_ts[the_t] if the_t < len(delta_ts) else 0.0
        for the_c in range(image.getSizeC()):
            for the_z in range(image.getSizeZ()):
                p_info = omero.model.PlaneInfoI()
                p_info.theZ = rint(the_z)
                p_info.theC = rint(the_c)
                p_info.theT = rint(the_t)
                p_info.deltaT = TimeI(d_t, UnitsTime.SECOND)
                p_info.pixels = omero.model.PixelsI(pixels_id, False)
                plane_infos.append(p_info)
    conn.getUpdateService().saveAndReturnArray(plane_infos)


def _channel_wavelength(entry, kind):
    keys = (f"{kind}_wavelength", f"{kind}Wavelength",
            f"{kind.capitalize()}Wavelength")
    value = next((entry[key] for key in keys if key in entry), None)
    if value is None:
        return None
    unit_keys = (f"{kind}_wavelength_unit", f"{kind}WavelengthUnit",
                 f"{kind.capitalize()}WavelengthUnit")
    unit_name = next((entry[key] for key in unit_keys
                      if entry.get(key) is not None), "nm")
    try:
        if isinstance(value, bool):
            raise ValueError("boolean wavelength")
        number = float(value)
        if not isfinite(number) or number <= 0:
            raise ValueError("wavelength must be positive and finite")
        symbol_units = {
            "nm": UnitsLength.NANOMETER, "um": UnitsLength.MICROMETER,
            "\u00b5m": UnitsLength.MICROMETER, "\u03bcm": UnitsLength.MICROMETER,
        }
        unit_text = str(unit_name).strip().lower()
        unit = (symbol_units.get(unit_text)
                or zarr_import.get_unit_length(unit_text))
        if unit in (None, UnitsLength.PIXEL, UnitsLength.REFERENCEFRAME):
            raise ValueError("wavelength requires a physical length unit")
        wavelength = LengthI(LengthI(number, unit), UnitsLength.NANOMETER)
        if not isfinite(wavelength.getValue()) or wavelength.getValue() <= 0:
            raise ValueError("converted wavelength must be positive and finite")
        return wavelength
    except (TypeError, ValueError, OverflowError):
        logger.warning(
            "Ignoring invalid %s wavelength %r with unit %r",
            kind, value, unit_name,
        )
        return None


def channel_wavelengths(omero_attrs: dict) -> list:
    """Return the valid wavelengths of each channel, in channel order.

    Args:
        omero_attrs (dict): The ``omero`` attributes of an image.

    Returns:
        list[dict]: Per channel, ``excitationWave`` and ``emissionWave``
        lengths in nanometres where valid; invalid values are logged.
    """
    values = []
    for entry in omero_attrs.get("channels", []):
        wavelengths = {}
        for kind, field in (("excitation", "excitationWave"),
                            ("emission", "emissionWave")):
            value = _channel_wavelength(entry, kind)
            if value is not None:
                wavelengths[field] = value
        values.append(wavelengths)
    return values


def save_channel_wavelengths(conn, image, values: list) -> None:
    """Save per-channel wavelengths from :func:`channel_wavelengths`.

    Args:
        conn: Connection to OMERO.
        image (ImageWrapper): The Image whose LogicalChannels change.
        values (list): Output of :func:`channel_wavelengths`.
    """
    changed = []
    for channel, wavelengths in zip(image.getChannels(noRE=True), values):
        if wavelengths:
            logical = channel.getLogicalChannel()._obj
            for field, value in wavelengths.items():
                setattr(logical, field, value)
            changed.append(logical)
    if changed:
        conn.getUpdateService().saveAndReturnArray(changed)


def _target_id(value: str) -> int:
    """Return the ID of ``<Type>:<id>`` or ``<id>``."""
    return int(str(value).split(":")[-1])


def _screen_for_plate(conn, target: str):
    """Return the target Screen, or one named after a target Dataset.

    Import orders for a Plate may name a Dataset; the Plate then goes into a
    Screen of the same name, which is created when missing.
    """
    target_id = _target_id(target)
    screen = conn.getObject("Screen", attributes={"id": target_id})
    if screen is not None:
        return screen
    dataset = conn.getObject("Dataset", attributes={"id": target_id})
    if dataset is None:
        return None
    name = dataset.getName()
    screen = conn.getObject("Screen", attributes={"name": name})
    if screen is not None:
        logger.info(f"Plate target is Dataset {target_id}; using Screen "
                    f"{screen.getId()} named {name!r}")
        return screen
    new_screen = omero.model.ScreenI()
    new_screen.name = rstring(name)
    saved = conn.getUpdateService().saveAndReturnObject(new_screen)
    logger.info(f"Plate target is Dataset {target_id}; created Screen "
                f"{saved.getId().getValue()} named {name!r}")
    return conn.getObject("Screen", saved.getId().getValue())


def link_to_target(conn, obj, target: Optional[str] = None,
                   target_by_name: Optional[str] = None) -> bool:
    """Link a new Image to a Dataset, or a new Plate to a Screen.

    Args:
        conn: Connection of the owner of ``obj``.
        obj (ImageI | PlateI): The new object.
        target (str): ID of the Dataset or Screen, optionally prefixed
            ``Dataset:`` or ``Screen:``. For a Plate, a Dataset ID links it
            to a Screen of the same name.
        target_by_name (str): Name of the container, when ``target`` is unset.

    Returns:
        bool: Whether the object was linked.
    """
    is_plate = isinstance(obj, omero.model.PlateI)
    kind = "Screen" if is_plate else "Dataset"
    if target and is_plate:
        container = _screen_for_plate(conn, target)
    elif target:
        container = conn.getObject("Dataset", attributes={"id": _target_id(target)})
    else:
        container = conn.getObject(kind, attributes={"name": target_by_name})
    object_type = "Plate" if is_plate else "Image"
    if container is None:
        logger.warning(f"{kind} {target or target_by_name!r} not found; "
                       f"{object_type} {obj.getId().getValue()} is not linked")
        return False
    if is_plate:
        link = omero.model.ScreenPlateLinkI()
        link.parent = omero.model.ScreenI(container.getId(), False)
        link.child = omero.model.PlateI(obj.getId(), False)
    else:
        link = omero.model.DatasetImageLinkI()
        link.parent = omero.model.DatasetI(container.getId(), False)
        link.child = omero.model.ImageI(obj.getId(), False)
    conn.getUpdateService().saveObject(link)
    logger.info(f"Linked {object_type} {obj.getId().getValue()} to {kind} "
                f"{container.getId()}")
    return True
