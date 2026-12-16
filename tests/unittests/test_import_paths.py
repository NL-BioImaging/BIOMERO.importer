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


@pytest.mark.parametrize("uri", REMOTE_OR_RELATIVE)
def test_import_zarr_never_opens_a_remote_store(monkeypatch, uri):
    import zarr

    importer, _ = make_importer(monkeypatch, [], {})
    monkeypatch.setattr(module, "SHALLOW_ZARR_ENABLED", False)
    from_url = MagicMock()
    monkeypatch.setattr(zarr.storage.FsspecStore, "from_url", from_url)
    conn = MagicMock()
    conn.keepAlive.return_value = True

    with pytest.raises(ValueError):
        importer.import_zarr(conn, uri=uri, target=1)

    from_url.assert_not_called()
