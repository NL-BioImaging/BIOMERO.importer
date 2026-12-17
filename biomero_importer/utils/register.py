#!/usr/bin/env python
# -*- coding: utf-8 -*-

#
# Copyright (C) 2025 University of Dundee & Open Microscopy Environment.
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
- channel wavelengths, PlaneInfo ``deltaT`` and an empty physical size Z
  where the Zarr gives no unit, saved after registration by
  :func:`set_registered_metadata`.
"""

from copy import deepcopy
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

# Objects loaded or saved per OMERO call when setting metadata.
BATCH_SIZE = 500

load_attrs = zarr_import.load_attrs


def open_store(uri, endpoint=None, nosignrequest=False):
    """Open a Zarr store read-only from a local path or a remote URL."""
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


def register_zarr(conn, uri, name=None, endpoint=None, nosignrequest=False,
                  plate_label_paths=None, plate_label_name=None):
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
        tuple[list, dict, list]: The new ``omero.model`` Images or Plate, not
        yet linked to a container; the root attributes of the store; and
        ``(image_id, store, image_path)`` per Image for
        :func:`set_registered_metadata`.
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
            plate, fields = register_label_plate(
                conn, store, attrs, {**kwargs, "uri": uri},
                plate_label_paths or {}, plate_label_name,
            )
        else:
            plate = zarr_import.import_plate(
                conn, store, attrs, {**kwargs, "uri": uri},
            )
            fields = plate_fields(conn, store, attrs, plate.getId().getValue())
        return [plate], attrs, fields

    if attrs.get("bioformats2raw.layout") == 3:
        images = zarr_import.import_zarr(conn, uri, **kwargs)
        paths = [str(series) for series in range(len(images))]
    else:
        image_attrs = with_label_display(store, attrs, uri)
        images = [zarr_import.import_image(
            conn, store, {**kwargs, "uri": uri}, image_attrs,
        )]
        paths = [None]
    fields = [(image.getId().getValue(), store, image_path)
              for image, image_path in zip(images, paths)]
    return images, attrs, fields


def _well_samples(store, plate_attrs):
    """Yield each well once, in the order omero-cli-zarr creates them."""
    seen = set()
    for well in plate_attrs["wells"]:
        if well["path"] in seen:
            continue
        seen.add(well["path"])
        samples = load_attrs(store, well["path"])["well"]["images"]
        yield well, samples


def plate_fields(conn, store, attrs, plate_id):
    """Pair each field Image of a new Plate with its Zarr image path.

    omero-cli-zarr creates the field Images of a well in the order the well
    lists them, so their IDs ascend in that order.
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
                "Plate %s well %s has %s Images for %s Zarr fields; "
                "skipping its channel and time metadata",
                plate_id, well["path"], len(ids), len(samples),
            )
            continue
        for image_id, sample in zip(ids, samples):
            fields.append(
                (image_id, store, f"{well['path']}/{sample['path']}"))
    return fields


def register_label_plate(conn, store, attrs, kwargs, label_paths, label_name):
    """Create a Plate whose field pixels come from one label store each.

    omero-cli-zarr reads every field from the Plate store; shallow label
    results keep each field's label in its own store, so this loop reuses
    its building blocks with a store per field.

    Returns:
        tuple: The saved Plate and ``(image_id, store, None)`` per field.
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


def _is_label_uri(uri):
    """Whether the URI points into the ``labels`` group of an OME-Zarr."""
    parts = urlsplit(str(uri).replace("\\", "/")).path.split("/")
    return any(
        part.endswith(".zarr") and "labels" in parts[index + 1:-1]
        for index, part in enumerate(parts)
    )


def with_label_display(store, attrs, uri, image_path=None, is_label=False):
    """Return ``attrs`` with label display defaults when it is a label."""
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


def _chunks(values):
    size = BATCH_SIZE
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _unitless_unit_z(attrs):
    """Whether the Zarr gives Z a scale of 1 without a unit.

    omero-cli-zarr stores that as "1 pixel"; BIOMERO leaves Z empty, as a
    plain default scale says nothing about the Z spacing.
    """
    multiscale = (attrs.get("multiscales") or [{}])[0]
    axes = multiscale.get("axes") or []
    datasets = multiscale.get("datasets") or [{}]
    for transform in datasets[0].get("coordinateTransformations", []):
        if transform.get("type") != "scale":
            continue
        for axis, value in zip(axes, transform.get("scale", [])):
            if isinstance(axis, dict) and axis.get("name") == "z":
                return value == 1 and not axis.get("unit")
    return False


def image_metadata(attrs):
    """Return the wavelengths, ``deltaT`` values and Z flag of one image."""
    omero_info = attrs.get("omero")
    wavelengths = (
        channel_wavelengths(omero_info) if isinstance(omero_info, dict) else []
    )
    multiscales = attrs.get("multiscales") or [{}]
    delta_ts = multiscales[0].get("metadata", {}).get("deltaT", [])
    return wavelengths, delta_ts, _unitless_unit_z(attrs)


def set_registered_metadata(conn, fields):
    """Save the metadata omero-cli-zarr does not set on new Images.

    Sets channel excitation and emission wavelengths, PlaneInfo ``deltaT``
    and an empty physical size Z where the Zarr gives no unit. Images are
    loaded and saved in batches of :data:`BATCH_SIZE`.

    Args:
        fields (list): ``(image_id, store, image_path)`` per Image, as
            :func:`register_zarr` returns them.
    """
    wanted = {}
    for image_id, store, image_path in fields:
        wavelengths, delta_ts, clear_z = image_metadata(
            load_attrs(store, image_path))
        if any(wavelengths) or delta_ts or clear_z:
            wanted[image_id] = (wavelengths, delta_ts, clear_z)
    if not wanted:
        return
    update_service = conn.getUpdateService()
    pixels, details = [], []
    for ids in _chunks(list(wanted)):
        for image in conn.getObjects("Image", ids):
            wavelengths, delta_ts, clear_z = wanted[image.getId()]
            if any(wavelengths):
                details.extend(logical_channels(image, wavelengths))
            if delta_ts:
                details.extend(plane_infos(image, delta_ts))
            if clear_z:
                primary = image.getPrimaryPixels()._obj
                primary.setPhysicalSizeZ(None)
                pixels.append(primary)
    for batch in (pixels, details):
        for objects in _chunks(batch):
            update_service.saveArray(objects)


def set_image_metadata(conn, store, image_id, image_path=None):
    """Save the metadata of one Image; see :func:`set_registered_metadata`."""
    set_registered_metadata(conn, [(image_id, store, image_path)])


def plane_infos(image, delta_ts):
    """Return PlaneInfo with ``deltaT`` in seconds for every plane."""
    pixels_id = image.getPrimaryPixels().getId()
    planes = []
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
                planes.append(p_info)
    return planes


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


def channel_wavelengths(omero_attrs):
    """Return the valid wavelengths of each channel, in channel order."""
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


def logical_channels(image, values):
    """Return the LogicalChannels of ``image`` with wavelengths applied."""
    changed = []
    for channel, wavelengths in zip(image.getChannels(noRE=True), values):
        if wavelengths:
            logical = channel.getLogicalChannel()._obj
            for field, value in wavelengths.items():
                setattr(logical, field, value)
            changed.append(logical)
    return changed


def set_channel_wavelengths(conn, image, omero_attrs):
    """Save supplied physical channel metadata without opening pixel data."""
    values = channel_wavelengths(omero_attrs)
    if any(values):
        changed = logical_channels(image, values)
        if changed:
            conn.getUpdateService().saveAndReturnArray(changed)


def link_to_target(args, conn, obj):
    is_plate = isinstance(obj, omero.model.PlateI)

    target = None
    if args.target:
        if is_plate:
            screen_id = args.target
            if screen_id.startswith("Screen:"):
                screen_id = screen_id.split(":")[1]
            target = conn.getObject("Screen", attributes={'id': int(screen_id)})
            if target is None:
                # If target screen not found, check if it's a Dataset ID
                ds = conn.getObject("Dataset", attributes={'id': int(screen_id)})
                if ds:
                    ds_name = ds.getName()
                    print(f"Target is Dataset '{ds_name}' (ID {screen_id}) but registering a Plate. Finding or creating a Screen with name '{ds_name}'...")
                    # Find if a Screen with same name exists
                    existing_screen = conn.getObject("Screen", attributes={'name': ds_name})
                    if existing_screen:
                        target = existing_screen
                        print(f"Found existing Screen '{ds_name}' (ID {target.getId()})")
                    else:
                        new_screen = omero.model.ScreenI()
                        new_screen.name = rstring(ds_name)
                        saved_screen = conn.getUpdateService().saveAndReturnObject(new_screen)
                        target = conn.getObject("Screen", saved_screen.getId().getValue())
                        print(f"Created new Screen '{ds_name}' (ID {target.getId()})")
        else:
            dataset_id = args.target
            if dataset_id.startswith("Dataset:"):
                dataset_id = dataset_id.split(":")[1]
            target = conn.getObject("Dataset", attributes={'id': int(dataset_id)})
    else:
        if is_plate:
            target = conn.getObject("Screen", attributes={'name': args.target_by_name})
        else:
            target = conn.getObject("Dataset", attributes={'name': args.target_by_name})

    if target is None:
        print("Target not found")
        return

    if is_plate:
        link = omero.model.ScreenPlateLinkI()
        link.parent = omero.model.ScreenI(target.getId(), False)
        link.child = omero.model.PlateI(obj.getId(), False)
        conn.getUpdateService().saveObject(link)
        print("Linked to Screen", target.getId())
    else:
        link = omero.model.DatasetImageLinkI()
        link.parent = omero.model.DatasetI(target.getId(), False)
        link.child = omero.model.ImageI(obj.getId(), False)
        conn.getUpdateService().saveObject(link)
        print("Linked to Dataset", target.getId())
