# -*- coding: utf-8 -*-
# Copyright (C) 2026 Torec Luik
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

"""Import orders may only reference local files inside the import folders."""

import os
from unittest.mock import MagicMock

import pytest

from biomero_importer.utils import importer as module


REMOTE_OR_RELATIVE = [
    "s3://bucket/image.zarr",
    "https://example.org/image.zarr",
    "file:///data/image.zarr",
    "relative/image.zarr",
]


@pytest.fixture
def roots(tmp_path, monkeypatch):
    mount = tmp_path / "data"
    outside = tmp_path / "outside"
    (mount / "group").mkdir(parents=True)
    outside.mkdir()
    monkeypatch.delenv("IMPORT_MOUNT_PATH", raising=False)
    monkeypatch.delenv("UPLOADER_DESTINATION_DIR", raising=False)
    return mount, outside


def as_order_path(path):
    """Spell a temporary path the way orders do, with forward slashes."""
    return "/" + str(path).replace("\\", "/").split(":", 1)[-1].lstrip("/")


def make_importer(monkeypatch, files, config):
    for name in ("HOST", "PASSWORD", "USER", "PORT"):
        monkeypatch.setenv("OMERO_" + name, "test")
    gateway = MagicMock()
    monkeypatch.setattr(module, "BlitzGateway", gateway)
    importer = module.DataPackageImporter(config, {
        "UUID": "order", "Username": "alice", "Group": "group",
        "DestinationID": 1, "DestinationType": "Dataset", "Files": files,
    })
    return importer, gateway


def test_allowed_roots_come_from_settings_and_environment(monkeypatch):
    monkeypatch.delenv("UPLOADER_DESTINATION_DIR", raising=False)
    monkeypatch.setenv("IMPORT_MOUNT_PATH", "/mnt/import")

    assert module.allowed_import_roots(
        {"base_dir": "/data", "allowed_import_roots": ["/extra"]}
    ) == ["/data", "/mnt/import", "/tus_destination", "/extra"]

    monkeypatch.setenv("UPLOADER_DESTINATION_DIR", "/uploads")
    monkeypatch.delenv("IMPORT_MOUNT_PATH")
    assert module.allowed_import_roots({}) == ["/data", "/uploads"]


def test_local_paths_inside_roots_are_allowed(roots):
    mount, _ = roots
    assert module.is_allowed_import_path(
        as_order_path(mount / "group" / "image.tif"), [str(mount)]
    )


@pytest.mark.parametrize("path", REMOTE_OR_RELATIVE)
def test_urls_and_relative_paths_are_refused(roots, path):
    mount, _ = roots
    assert not module.is_allowed_import_path(path, [str(mount)])


def test_paths_leaving_the_roots_are_refused(roots):
    mount, outside = roots
    for path in (
        as_order_path(outside / "image.tif"),
        as_order_path(mount) + "/group/../../outside/image.tif",
    ):
        assert not module.is_allowed_import_path(path, [str(mount)])


def test_symlink_out_of_the_roots_is_refused(roots):
    mount, outside = roots
    link = mount / "group" / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links unavailable")
    assert not module.is_allowed_import_path(
        as_order_path(link / "image.tif"), [str(mount)]
    )


@pytest.mark.parametrize(
    "path", REMOTE_OR_RELATIVE + ["/etc/passwd", "/data/../etc/passwd"]
)
def test_order_with_refused_path_is_failed_before_any_work(monkeypatch, path):
    monkeypatch.delenv("IMPORT_MOUNT_PATH", raising=False)
    importer, gateway = make_importer(
        monkeypatch, ["/data/group/ok.tif", path], {"base_dir": "/data"}
    )

    assert importer.import_data_package() == ([], [], True)

    gateway.assert_not_called()
    assert importer.data_package["Description"] == module.ORDER_PATHS_REFUSED


def test_order_inside_configured_roots_proceeds(monkeypatch, roots):
    mount, outside = roots
    importer, gateway = make_importer(
        monkeypatch,
        [as_order_path(mount / "group" / "a.tif"),
         as_order_path(outside / "b.tif")],
        {"base_dir": as_order_path(mount),
         "allowed_import_roots": [as_order_path(outside)]},
    )
    gateway.return_value.__enter__.return_value.connect.return_value = False

    importer.import_data_package()

    gateway.assert_called()
    assert "Description" not in importer.data_package


@pytest.fixture
def zarr_import(monkeypatch):
    """An importer for ``import_zarr`` with the omero-cli-zarr registration mocked."""
    from biomero_importer.utils import register

    importer, _ = make_importer(monkeypatch, [], {})
    monkeypatch.setattr(module, "SHALLOW_ZARR_ENABLED", False)
    register_zarr = MagicMock(return_value=([], {}, []))
    monkeypatch.setattr(register, "register_zarr", register_zarr)
    monkeypatch.setattr(register, "set_registered_metadata", MagicMock())
    conn = MagicMock()
    conn.keepAlive.return_value = True
    return importer, conn, register_zarr


@pytest.mark.parametrize("uri", REMOTE_OR_RELATIVE)
def test_import_zarr_never_registers_a_remote_store(zarr_import, uri):
    importer, conn, register_zarr = zarr_import

    with pytest.raises(ValueError, match="Only local Zarr paths"):
        importer.import_zarr(conn, uri=uri, target=1)

    register_zarr.assert_not_called()


def test_import_zarr_registers_a_local_store(zarr_import):
    importer, conn, register_zarr = zarr_import

    importer.import_zarr(conn, uri="/data/group/image.zarr", target=1)

    assert register_zarr.call_args.args[1] == "/data/group/image.zarr"


@pytest.fixture
def shallow_import(zarr_import, monkeypatch):
    """``import_zarr`` with shallow registration on and a stubbed resolver."""
    from types import SimpleNamespace
    from biomero_importer.utils import result_zarr

    importer, conn, register_zarr = zarr_import
    monkeypatch.setattr(module, "SHALLOW_ZARR_ENABLED", True)

    def resolve_to(path):
        registration = SimpleNamespace(
            registration_path=path, plate_label_name=None, kind="image",
            plate_label_paths={"labels": "/data/group/labels.zarr"},
        )
        monkeypatch.setattr(
            result_zarr, "resolve_shallow_registration",
            lambda *args, **kwargs: registration,
        )

    return importer, conn, register_zarr, resolve_to


def test_import_zarr_registers_a_local_shallow_resolved_store(shallow_import):
    importer, conn, register_zarr, resolve_to = shallow_import
    resolve_to("/data/group/backing.zarr")

    importer.import_zarr(conn, uri="/data/group/image.zarr", target=1)

    assert register_zarr.call_args.args[1] == "/data/group/backing.zarr"
    assert register_zarr.call_args.kwargs["plate_label_paths"] == {
        "labels": "/data/group/labels.zarr"}


@pytest.mark.parametrize("resolved", REMOTE_OR_RELATIVE)
def test_import_zarr_never_registers_a_remote_shallow_resolved_store(
        shallow_import, resolved):
    importer, conn, register_zarr, resolve_to = shallow_import
    resolve_to(resolved)

    with pytest.raises(ValueError, match="Only local Zarr paths"):
        importer.import_zarr(conn, uri="/data/group/image.zarr", target=1)

    register_zarr.assert_not_called()



def link_folder(target, link):
    """Link ``link`` to folder ``target``; junction on Windows, else skip."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        try:
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
            return
        except (ImportError, OSError):
            pass
    pytest.skip("symbolic links unavailable")


@pytest.fixture
def linked(roots, tmp_path):
    """Setup (a): a group folder that is a link; (b): a link inside one."""
    mount, _ = roots
    storage = tmp_path / "nfs"
    (storage / "grpL").mkdir(parents=True)
    (storage / "proj").mkdir()
    link_folder(storage / "grpL", mount / "grpL")
    link_folder(storage / "proj", mount / "group" / "proj")
    module.parse_allowed_import_roots.cache_clear()
    yield mount, storage
    module.parse_allowed_import_roots.cache_clear()


def check(path, config):
    roots = module.allowed_import_roots(config)
    return module.is_allowed_import_path(
        path, roots, module.allowed_link_targets(config)
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_linked_storage_needs_allowed_import_roots(monkeypatch, linked, enabled):
    mount, storage = linked
    if enabled:
        monkeypatch.setenv("ALLOWED_IMPORT_ROOTS", str(storage))
    else:
        monkeypatch.delenv("ALLOWED_IMPORT_ROOTS", raising=False)
    config = {"base_dir": str(mount)}

    assert check(str(mount / "grpL" / "l.tif"), config) is enabled
    assert check(str(mount / "group" / "proj" / "p.tif"), config) is enabled
    assert check(str(mount / "group" / "a.tif"), config)


def test_listed_folder_cannot_be_named_directly(monkeypatch, linked):
    mount, storage = linked
    monkeypatch.setenv("ALLOWED_IMPORT_ROOTS", str(storage))
    config = {"base_dir": str(mount)}

    assert not check(str(storage / "proj" / "p.tif"), config)
    assert not check(str(mount / ".." / "nfs" / "proj" / "p.tif"), config)


def test_settings_roots_and_environment_are_merged(monkeypatch, linked, tmp_path):
    mount, storage = linked
    extra = tmp_path / "extra"
    extra.mkdir()
    link_folder(extra, mount / "group" / "extra")
    monkeypatch.setenv("ALLOWED_IMPORT_ROOTS", str(storage / "proj"))
    config = {"base_dir": str(mount), "allowed_import_roots": [str(extra)]}

    # settings.yml folders may be named directly and linked to.
    assert check(str(extra / "e.tif"), config)
    assert check(str(mount / "group" / "extra" / "e.tif"), config)
    # Environment folders only through links.
    assert check(str(mount / "group" / "proj" / "p.tif"), config)
    assert not check(str(mount / "grpL" / "l.tif"), config)


def test_invalid_entries_are_ignored_with_a_warning(monkeypatch, linked, caplog):
    mount, storage = linked
    monkeypatch.chdir(storage)
    monkeypatch.setenv("IMPORT_MOUNT_PATH", str(mount))
    monkeypatch.setenv(
        "ALLOWED_IMPORT_ROOTS",
        os.pathsep.join(
            ["proj", "", os.path.abspath(os.sep), str(mount), str(mount.parent)]
        ),
    )
    config = {"base_dir": str(mount / "group")}

    with caplog.at_level("WARNING", logger=module.__name__):
        assert module.allowed_link_targets(config) == []
    assert len(caplog.records) == 4
    assert not check(str(mount / "group" / "proj" / "p.tif"), config)


def test_unset_or_empty_gives_no_link_targets(monkeypatch, caplog):
    module.parse_allowed_import_roots.cache_clear()
    for value in (None, "", "  "):
        if value is None:
            monkeypatch.delenv("ALLOWED_IMPORT_ROOTS", raising=False)
        else:
            monkeypatch.setenv("ALLOWED_IMPORT_ROOTS", value)
        with caplog.at_level("WARNING", logger=module.__name__):
            assert module.allowed_link_targets({"base_dir": "/data"}) == []
    assert caplog.records == []


def test_order_through_listed_link_proceeds(monkeypatch, linked):
    mount, storage = linked
    monkeypatch.setenv("ALLOWED_IMPORT_ROOTS", str(storage))
    importer, gateway = make_importer(
        monkeypatch, [str(mount / "group" / "proj" / "p.tif")],
        {"base_dir": str(mount)},
    )
    gateway.return_value.__enter__.return_value.connect.return_value = False

    importer.import_data_package()

    gateway.assert_called()
    assert "Description" not in importer.data_package


def test_filesystem_root_is_ignored_with_a_warning(caplog):
    module.parse_allowed_import_roots.cache_clear()
    with caplog.at_level("WARNING", logger=module.__name__):
        assert module.parse_allowed_import_roots(os.path.abspath(os.sep)) == ()
    assert len(caplog.records) == 1
    module.parse_allowed_import_roots.cache_clear()


def test_entry_inside_the_mount_is_accepted_with_a_warning(tmp_path, caplog):
    module.parse_allowed_import_roots.cache_clear()
    mount = tmp_path / "data"
    inside = os.path.realpath(mount / "shared")
    with caplog.at_level("WARNING", logger=module.__name__):
        assert module.parse_allowed_import_roots(
            inside, (str(mount),)
        ) == (inside,)
    assert len(caplog.records) == 1
    module.parse_allowed_import_roots.cache_clear()


def test_link_to_folder_that_is_not_listed_is_refused(monkeypatch, linked, tmp_path):
    mount, storage = linked
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv("ALLOWED_IMPORT_ROOTS", str(other))
    config = {"base_dir": str(mount)}

    assert not check(str(mount / "group" / "proj" / "p.tif"), config)
    assert not check(str(mount / "grpL" / "l.tif"), config)


def test_containment_across_drives_is_false():
    # commonpath raises ValueError for paths on different Windows drives.
    assert module._contains("C:\\data" if os.name == "nt" else "/data", "relative") is False
