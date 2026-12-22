# SPDX-License-Identifier: AGPL-3.0-only

"""ADS-300: image upload sources. Image data, one allowed folder on local installs, and copies between accounts."""

import base64
import io
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image as PILImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from armavita_meta_ads_mcp.core import ad_tools, http_mode, media_root
from armavita_meta_ads_mcp.core.ad_tools import upload_ad_image_asset, upload_ad_video_asset

OK = {"images": {"h1": {"hash": "h1", "url": "https://scontent.example/x.png"}}}


def _png_bytes():
    buffer = io.BytesIO()
    PILImage.new("RGB", (4, 4), (1, 2, 3)).save(buffer, format="PNG")
    return buffer.getvalue()


def _err(raw):
    e = json.loads(raw)["error"]
    return e if isinstance(e, str) else json.dumps(e)


@pytest.fixture
def root(tmp_path, monkeypatch):
    media = tmp_path / "media"
    (media / "campaign").mkdir(parents=True)
    (media / "campaign" / "cover.png").write_bytes(_png_bytes())
    (tmp_path / "secret.png").write_bytes(_png_bytes())
    monkeypatch.setenv("META_MEDIA_ROOT", str(media))
    monkeypatch.setattr(http_mode, "is_enabled", lambda: False)
    return media


async def _upload(**kw):
    with patch.object(ad_tools, "make_api_request", new_callable=AsyncMock, return_value=OK) as api:
        raw = await upload_ad_image_asset(ad_account_id="act_1", meta_access_token="t", **kw)
    return raw, api


# --- local files -----------------------------------------------------------------


async def test_a_file_inside_the_folder_uploads(root):
    raw, api = await _upload(image_file_path="campaign/cover.png")
    assert json.loads(raw)["ad_image_hash"] == "h1"
    assert api.await_args.args[2]["bytes"] == base64.b64encode(_png_bytes()).decode()
    assert api.await_args.args[2]["name"] == "cover.png"


@pytest.mark.parametrize("path, says", [
    ("../secret.png", "'..'"),
    ("campaign/../../secret.png", "'..'"),
    ("/etc/hostname.png", "absolute"),
    ("~/secret.png", "absolute"),
    ("C:\\x\\secret.png", "absolute"),
    ("campaign/missing.png", "No readable file"),
    ("campaign", "No readable file"),  # no '.', so not a path: treated as (invalid) base64
])
async def test_paths_outside_or_missing_are_refused(root, path, says):
    raw, api = await _upload(image_file_path=path)
    api.assert_not_called()
    if path == "campaign":
        assert "image" in _err(raw).lower()
    else:
        assert says in _err(raw)


async def test_a_symlink_out_of_the_folder_is_refused(root):
    os.symlink(root.parent / "secret.png", root / "campaign" / "escape.png")
    raw, api = await _upload(image_file_path="campaign/escape.png")
    api.assert_not_called()
    assert "outside META_MEDIA_ROOT" in _err(raw)


async def test_a_directory_is_not_a_file(root):
    (root / "folder.png").mkdir()
    raw, api = await _upload(image_file_path="folder.png")
    api.assert_not_called()
    assert "regular file" in _err(raw)


async def test_no_folder_means_no_local_files(root, monkeypatch):
    monkeypatch.delenv("META_MEDIA_ROOT")
    raw, api = await _upload(image_file_path="campaign/cover.png")
    api.assert_not_called()
    assert _err(raw) == media_root.NOT_CONFIGURED


async def test_a_relative_folder_setting_is_refused(root, monkeypatch):
    monkeypatch.setenv("META_MEDIA_ROOT", "media")
    raw, api = await _upload(image_file_path="campaign/cover.png")
    api.assert_not_called()
    assert "absolute folder" in _err(raw)


async def test_http_mode_never_reads_the_disk(root, monkeypatch):
    monkeypatch.setattr(http_mode, "is_enabled", lambda: True)
    with patch.object(media_root, "resolve") as resolve:
        raw, api = await _upload(image_file_path="campaign/cover.png")
    resolve.assert_not_called()  # ADS-50: the server's disk is never read in HTTP mode
    api.assert_not_called()  # treated as base64, which it isn't
    assert "image" in _err(raw).lower()


async def test_jpeg_base64_starting_with_a_slash_is_still_data(root):
    jpeg = io.BytesIO()
    PILImage.new("RGB", (4, 4)).save(jpeg, format="JPEG")
    encoded = base64.b64encode(jpeg.getvalue()).decode()
    assert encoded.startswith("/9j/")
    raw, api = await _upload(image_file_path=encoded)
    assert api.await_args.args[2]["bytes"] == encoded


async def test_videos_follow_the_same_folder_rule(root):
    (root / "clip.mp4").write_bytes(b"\x00" * 64)
    with patch.object(ad_tools, "make_api_request", new_callable=AsyncMock, return_value={"id": "9"}) as api:
        ok = await upload_ad_video_asset(ad_account_id="act_1", video_file_path="clip.mp4", meta_access_token="t")
        bad = await upload_ad_video_asset(ad_account_id="act_1", video_file_path="../secret.png", meta_access_token="t")
    assert api.await_count == 1 and "error" not in json.loads(ok)
    assert "'..'" in _err(bad)


# --- copying between accounts --------------------------------------------------


async def test_copy_sends_copy_from_and_nothing_else(root):
    raw, api = await _upload(source_ad_account_id="act_2", source_image_hash="abc_123-x")
    endpoint, _, params = api.await_args.args[:3]
    assert endpoint == "act_1/adimages" and api.await_args.kwargs["method"] == "POST"
    assert params == {"copy_from": json.dumps({"source_account_id": "2", "hash": "abc_123-x"})}
    assert json.loads(raw)["ad_image_hash"] == "h1"


@pytest.mark.parametrize("kw, says", [
    ({"source_ad_account_id": "act_2"}, "both"),
    ({"source_image_hash": "abc"}, "both"),
    ({"source_ad_account_id": "act_2", "source_image_hash": "a/b"}, "image hash"),
    ({"source_ad_account_id": "act_2", "source_image_hash": "x" * 129}, "image hash"),
    ({"source_ad_account_id": "act_1", "source_image_hash": "abc"}, "already in that account"),
    ({"source_ad_account_id": "act_2", "source_image_hash": "abc", "image_file_path": "campaign/cover.png"}, "exactly one source"),
    ({}, "exactly one source"),
])
async def test_copy_refusals(root, kw, says):
    raw, api = await _upload(**kw)
    api.assert_not_called()
    assert says in _err(raw)


async def test_the_source_account_goes_through_the_account_id_guard(root):
    raw, api = await _upload(source_ad_account_id="act_2/adimages", source_image_hash="abc")
    api.assert_not_called()
    assert "ad account ID" in _err(raw)


async def test_a_path_on_another_drive_is_refused_not_raised(root):
    # Windows: commonpath raises ValueError across drives (Errata's Low on ADS-300).
    with patch.object(media_root.os.path, "commonpath", side_effect=ValueError("different drives")):
        raw, api = await _upload(image_file_path="campaign/cover.png")
    api.assert_not_called()
    assert "outside META_MEDIA_ROOT" in _err(raw)
