# Copyright (C) 2025 ArmaVita LLC
# SPDX-License-Identifier: AGPL-3.0-only

"""Ads, creatives, and page-discovery tools."""

import base64
import io
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from mcp.server.fastmcp import Image

from . import empties, money, status_policy
from . import http_mode
from . import image_limits
from . import media_root
from .graph_client import McpToolError, make_api_request, meta_api_tool
from .graph_constants import graph_major
from .mcp_runtime import mcp_server
from mcp.types import ToolAnnotations
from .media_helpers import (
    download_image,
    extract_creative_image_urls,
    try_multiple_download_methods,
)

logger = logging.getLogger(__name__)

_AD_FIELDS = (
    "id,name,adset_id,campaign_id,status,creative,created_time,updated_time,"
    "bid_amount,conversion_domain,tracking_specs"
)
_CREATIVE_FIELDS = (
    "id,name,status,thumbnail_url,image_url,image_hash,object_story_spec,"
    "asset_feed_spec,image_urls_for_viewing,url_tags,link_url"
)
# Graph's AdCreative self_ai_disclosure (ADS-107). Meta accepts OPT_IN through the API with no
# error and then drops it: on Nov 20 three OPT_IN creatives (this server, and Graph Explorer
# straight to Graph) left Ads Manager's AI box off, while Meta's own connector set it. The
# field also reads back blank for every creative. So OPT_IN is refused (ADS-213).
_AI_DISCLOSURE_REFUSED = (
    "Meta drops self_ai_disclosure \"OPT_IN\" when it comes through the API: the creative "
    "would be made with the AI box off. Make this creative through Meta's own connector, or "
    "build it without OPT_IN and have the author tick the AI box on the ad in Ads Manager. "
    "Nothing was created."
)
_AI_DISCLOSURE_NOTE = (
    "Meta doesn't report the AI disclosure through the API: self_ai_disclosure reads blank for "
    "every creative, whatever was sent and whichever tool made it. Blank is not \"off\" and "
    "not a failed declaration. The AI box on the ad in Ads Manager is the only place to see it."
)
_PAGE_FIELDS = "id,name,username,category,fan_count,link,verification_status,picture"
_PREVIEW_FALLBACK_AD_FORMATS = (
    "DESKTOP_FEED_STANDARD",
    "MOBILE_FEED_STANDARD",
    "INSTAGRAM_STANDARD",
    "FACEBOOK_STORY_MOBILE",
    "INSTAGRAM_STORY",
)

_PLACEMENT_GROUP_TO_SPEC: Dict[str, Dict[str, List[str]]] = {
    "FEED": {
        "publisher_platforms": ["facebook", "instagram"],
        "facebook_positions": ["feed"],
        "instagram_positions": ["stream", "profile_feed"],
    },
    "STORY": {
        "publisher_platforms": ["facebook", "instagram"],
        "facebook_positions": ["story"],
        "instagram_positions": ["story"],
    },
    "MESSENGER": {"publisher_platforms": ["messenger"]},
    "INSTREAM_VIDEO": {
        "publisher_platforms": ["facebook"],
        "facebook_positions": ["instream_video"],
    },
    "SEARCH": {
        "publisher_platforms": ["facebook"],
        "facebook_positions": ["search"],
    },
    "SHOP": {
        "publisher_platforms": ["instagram"],
        "instagram_positions": ["shop"],
    },
    "AUDIENCE_NETWORK": {
        "publisher_platforms": ["audience_network"],
        "audience_network_positions": ["classic", "instream_video"],
    },
}


def _json(payload: Dict[str, Any]) -> str:
    return json.dumps(payload, indent=2)


def _normalize_ad_account_id(ad_account_id: str) -> str:
    ad_account_id = str(ad_account_id or "").strip()
    if not ad_account_id:
        return ""
    return ad_account_id if ad_account_id.startswith("act_") else f"act_{ad_account_id}"


def _preview_requires_ad_format(payload: Dict[str, Any]) -> bool:
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    if not error:
        return False
    message = json.dumps(error, default=str).lower()
    return "ad_format" in message and "required" in message


def _parse_json_list(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        parsed = json.loads(value)
        if isinstance(parsed, list):
            return parsed
    except (TypeError, ValueError):
        pass
    return value


def _normalize_list_argument(value: Any) -> Any:
    parsed = _parse_json_list(value)
    return parsed if parsed is not None else value


def _ensure_single_media_choice(
    ad_image_hash: Optional[str],
    ad_image_hashes: Optional[List[str]],
    ad_video_id: Optional[str],
) -> Optional[str]:
    chosen = sum(1 for item in (ad_image_hash, ad_image_hashes, ad_video_id) if item)
    if chosen > 1:
        return (
            "Only one media source allowed. Use ad_image_hash for one image, "
            "ad_image_hashes for variants, or ad_video_id for video creatives."
        )
    if chosen == 0:
        return "No media provided. Set ad_image_hash, ad_image_hashes, or ad_video_id."
    return None


def _normalize_flexible_asset_lists(
    primary_text: Optional[str],
    primary_text_variants: Optional[List[str]],
    headline_text: Optional[str],
    headline_variants: Optional[List[str]],
    description_text: Optional[str],
    description_variants: Optional[List[str]],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    if primary_text and primary_text_variants:
        return ({
            "error": "Cannot specify both 'primary_text' and 'primary_text_variants'.",
            "details": "Use primary_text for single text or primary_text_variants for multi-variant creatives.",
        }, {})
    if headline_text and headline_variants:
        return ({
            "error": "Cannot specify both 'headline_text' and 'headline_variants'.",
            "details": "Use headline_text for single text or headline_variants for multi-variant creatives.",
        }, {})
    if description_text and description_variants:
        return ({
            "error": "Cannot specify both 'description_text' and 'description_variants'.",
            "details": "Use description_text for single text or description_variants for multi-variant creatives.",
        }, {})

    normalized = {
        "primary_text_variants": list(primary_text_variants) if primary_text_variants else ([primary_text] if primary_text else []),
        "headline_variants": list(headline_variants) if headline_variants else ([headline_text] if headline_text else []),
        "description_variants": list(description_variants) if description_variants else ([description_text] if description_text else []),
    }

    if len(normalized["headline_variants"]) > 5:
        return ({"error": "Maximum 5 headline_variants allowed for dynamic creatives"}, {})
    if len(normalized["description_variants"]) > 5:
        return ({"error": "Maximum 5 description_variants allowed for dynamic creatives"}, {})

    # No client-side length checks on headlines or descriptions. Meta's 40/125
    # character figures are recommended display lengths (text past them is
    # truncated in some placements), not API limits: Graph accepts longer text
    # and returns its own error when a field is genuinely too long.

    return None, normalized


def _asset_text_entries(values: List[str]) -> List[Dict[str, str]]:
    return [{"text": str(value)} for value in values if str(value)]


def _resolve_default_ad_formats(
    ad_formats: Optional[List[str]],
    optimization_type: Optional[str],
    has_video: bool,
    has_image_variants: bool,
) -> List[str]:
    if ad_formats:
        return list(ad_formats)
    if has_video:
        return ["SINGLE_VIDEO"]
    if optimization_type == "DEGREES_OF_FREEDOM" and has_image_variants:
        return ["AUTOMATIC_FORMAT"]
    return ["SINGLE_IMAGE"]


def _translate_asset_customization_rules(
    rules: List[Dict[str, Any]],
    images_array: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Translate placement_groups-based rules into Meta asset labels + customization_spec."""
    if not rules or not any(isinstance(rule, dict) and rule.get("placement_groups") for rule in rules):
        return rules, images_array

    translated_rules: List[Dict[str, Any]] = []
    hash_to_label: Dict[str, str] = {}
    label_counter = 0

    for rule in rules:
        if not isinstance(rule, dict) or "placement_groups" not in rule:
            translated_rules.append(rule)
            continue

        groups = rule.get("placement_groups", [])
        customization_input = rule.get("customization_spec", {})

        publisher_platforms = set()
        facebook_positions = set()
        instagram_positions = set()
        audience_network_positions = set()

        for group in groups:
            mapping = _PLACEMENT_GROUP_TO_SPEC.get(str(group).upper(), {})
            publisher_platforms.update(mapping.get("publisher_platforms", []))
            facebook_positions.update(mapping.get("facebook_positions", []))
            instagram_positions.update(mapping.get("instagram_positions", []))
            audience_network_positions.update(mapping.get("audience_network_positions", []))

        customization_spec: Dict[str, Any] = {}
        if publisher_platforms:
            customization_spec["publisher_platforms"] = sorted(publisher_platforms)
        if facebook_positions:
            customization_spec["facebook_positions"] = sorted(facebook_positions)
        if instagram_positions:
            customization_spec["instagram_positions"] = sorted(instagram_positions)
        if audience_network_positions:
            customization_spec["audience_network_positions"] = sorted(audience_network_positions)

        for key in ("bodies", "titles", "description_variants", "link_urls", "call_to_action_types"):
            if key in customization_input:
                customization_spec[key] = customization_input[key]

        translated_rule: Dict[str, Any] = {"customization_spec": customization_spec}

        ad_image_hashes = customization_input.get("ad_image_hashes", []) if isinstance(customization_input, dict) else []
        video_ids = customization_input.get("video_ids", []) if isinstance(customization_input, dict) else []

        if ad_image_hashes:
            selected_hash = ad_image_hashes[0]
            if selected_hash not in hash_to_label:
                hash_to_label[selected_hash] = f"ARMAVITA_IMG_{label_counter}"
                label_counter += 1
            translated_rule["image_label"] = {"name": hash_to_label[selected_hash]}
        elif video_ids:
            selected_video = video_ids[0]
            if selected_video not in hash_to_label:
                hash_to_label[selected_video] = f"ARMAVITA_VID_{label_counter}"
                label_counter += 1
            translated_rule["video_label"] = {"name": hash_to_label[selected_video]}

        translated_rules.append(translated_rule)

    relabeled_images: List[Dict[str, Any]] = []
    for image in images_array:
        ad_image_hash = image.get("hash")
        if ad_image_hash and ad_image_hash in hash_to_label:
            updated = dict(image)
            updated["adlabels"] = [{"name": hash_to_label[ad_image_hash]}]
            relabeled_images.append(updated)
        else:
            relabeled_images.append(image)

    return translated_rules, relabeled_images


async def _fetch_video_thumbnail(ad_video_id: str, meta_access_token: str) -> Optional[str]:
    payload = await make_api_request(ad_video_id, meta_access_token, {"fields": "picture"})
    if isinstance(payload, dict):
        picture = payload.get("picture")
        if isinstance(picture, str) and picture:
            return picture
    return None


def _decode_json_if_string(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return value


def _build_image_from_bytes(raw: bytes) -> Image:
    # ADS-62: only JPEG/PNG/WEBP/GIF, size and pixel caps; raises image_limits.ImageRejected.
    image = image_limits.open_image(raw)
    if image.mode != "RGB":
        image = image.convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    return Image(data=buffer.getvalue(), format="jpeg")


def _ad_image_error(ad_id: str, stage: str, primary_text: str, meta_response: Optional[Dict[str, Any]] = None) -> None:
    payload: Dict[str, Any] = {
        "error": "read_ad_image_failed",
        "message": primary_text,
        "stage": stage,
        "ad_id": ad_id,
    }
    if meta_response is not None:
        payload["meta_response"] = meta_response
    raise McpToolError(json.dumps(payload, indent=2))


async def _get_creative_id_for_ad(ad_id: str, meta_access_token: str) -> Tuple[str, str]:
    ad_payload = await make_api_request(ad_id, meta_access_token, {"fields": "creative{id},account_id"})
    if isinstance(ad_payload, dict) and ad_payload.get("error"):
        _ad_image_error(ad_id, "fetch_ad", "Could not get ad data", ad_payload)

    ad_account_id = str(ad_payload.get("account_id", "")) if isinstance(ad_payload, dict) else ""
    creative = ad_payload.get("creative") if isinstance(ad_payload, dict) else None
    ad_creative_id = str(creative.get("id", "")) if isinstance(creative, dict) else ""

    if not ad_account_id:
        _ad_image_error(ad_id, "fetch_ad", "No account ID found in ad data", ad_payload)
    if not ad_creative_id:
        _ad_image_error(ad_id, "fetch_ad", "No creative ID found", ad_payload)

    return ad_account_id, ad_creative_id


async def _extract_creative_image_hashes(ad_creative_id: str, meta_access_token: str) -> List[str]:
    payload = await make_api_request(ad_creative_id, meta_access_token, {"fields": "id,name,image_hash,asset_feed_spec"})
    hashes: List[str] = []

    if isinstance(payload, dict):
        if payload.get("image_hash"):
            hashes.append(str(payload["image_hash"]))

        asset_feed = payload.get("asset_feed_spec")
        if isinstance(asset_feed, dict) and isinstance(asset_feed.get("images"), list):
            for entry in asset_feed["images"]:
                if isinstance(entry, dict) and entry.get("hash"):
                    hashes.append(str(entry["hash"]))

    deduped: List[str] = []
    seen = set()
    for value in hashes:
        if value and value not in seen:
            seen.add(value)
            deduped.append(value)
    return deduped


async def _load_fallback_creatives(ad_id: str, meta_access_token: str) -> Optional[Dict[str, Any]]:
    creatives_raw = await list_ad_creatives(ad_id=ad_id, meta_access_token=meta_access_token)
    creatives_payload = _decode_json_if_string(creatives_raw)

    if isinstance(creatives_payload, dict) and isinstance(creatives_payload.get("data"), str):
        creatives_payload = _decode_json_if_string(creatives_payload["data"])

    return creatives_payload if isinstance(creatives_payload, dict) else None


def _fallback_creative_image_url_from_payload(creatives_payload: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(creatives_payload, dict):
        return None
    rows = creatives_payload.get("data") if isinstance(creatives_payload.get("data"), list) else []
    if not rows:
        return None

    first = rows[0] if isinstance(rows[0], dict) else {}

    ordered_urls = extract_creative_image_urls(first)
    return ordered_urls[0] if ordered_urls else None


def _fallback_creative_image_hash_from_payload(creatives_payload: Optional[Dict[str, Any]]) -> Optional[str]:
    if not isinstance(creatives_payload, dict):
        return None

    rows = creatives_payload.get("data") if isinstance(creatives_payload.get("data"), list) else []
    for row in rows:
        if not isinstance(row, dict):
            continue
        direct_hash = row.get("image_hash") or row.get("ad_image_hash")
        if direct_hash:
            return str(direct_hash)

        object_story_spec = row.get("object_story_spec")
        if isinstance(object_story_spec, dict):
            link_data = object_story_spec.get("link_data")
            if isinstance(link_data, dict):
                link_hash = link_data.get("image_hash") or link_data.get("ad_image_hash")
                if link_hash:
                    return str(link_hash)

        asset_feed = row.get("asset_feed_spec")
        if isinstance(asset_feed, dict) and isinstance(asset_feed.get("images"), list):
            for image in asset_feed["images"]:
                if isinstance(image, dict) and image.get("hash"):
                    return str(image["hash"])
    return None


async def _load_image_url_from_hash(ad_account_id: str, meta_access_token: str, ad_image_hash: str) -> Optional[str]:
    endpoint = f"act_{ad_account_id}/adimages"
    payload = await make_api_request(
        endpoint,
        meta_access_token,
        {
            "fields": "hash,url,width,height,name,status",
            "hashes": json.dumps([ad_image_hash]),
        },
    )

    if isinstance(payload, dict) and payload.get("error"):
        return None

    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        return None

    first = rows[0] if isinstance(rows[0], dict) else {}
    url = first.get("url")
    return str(url) if url else None


def _build_tracking_specs(tracking_specs: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    if tracking_specs is None:
        return None
    return json.dumps(tracking_specs)


def _validate_tracking_specs(tracking_specs: Optional[List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    if tracking_specs is None:
        return None
    warnings: List[str] = []
    for index, spec in enumerate(tracking_specs):
        if not isinstance(spec, dict):
            return {"error": f"tracking_specs[{index}] must be an object"}
        if not spec.get("action.type") and not spec.get("action", {}).get("type"):
            warnings.append(f"tracking_specs[{index}] missing action.type")
    if warnings:
        return {"warnings": warnings}
    return None


def _build_carousel_story_spec(
    facebook_page_id: str,
    carousel_cards: List[Dict[str, Any]],
    primary_text: Optional[str],
    link_url: Optional[str],
) -> Dict[str, Any]:
    child_attachments: List[Dict[str, Any]] = []
    for card in carousel_cards:
        if not isinstance(card, dict):
            continue
        attachment: Dict[str, Any] = {}
        if card.get("link"):
            attachment["link"] = card["link"]
        if card.get("name"):
            attachment["name"] = card["name"]
        if card.get("description"):
            attachment["description"] = card["description"]
        if card.get("image_hash"):
            attachment["image_hash"] = card["image_hash"]
        if card.get("video_id"):
            attachment["video_id"] = card["video_id"]
        if card.get("call_to_action"):
            attachment["call_to_action"] = card["call_to_action"]
        if attachment:
            child_attachments.append(attachment)

    link_data: Dict[str, Any] = {"child_attachments": child_attachments}
    if primary_text:
        link_data["message"] = primary_text
    if link_url:
        link_data["link"] = link_url
    link_data["ad_formats"] = ["CAROUSEL"]

    return {
        "page_id": facebook_page_id,
        "link_data": link_data,
    }


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def list_ads(
    ad_account_id: str,
    meta_access_token: Optional[str] = None,
    page_size: int = 10,
    campaign_id: str = "",
    ad_set_id: str = "",
    page_cursor: str = "",
) -> str:
    """List ads under an ad account, optionally scoped to a campaign or ad set.

    Pass `campaign_id` or `ad_set_id` to narrow results; otherwise lists all ads
    on the account. Cursor-paginate with `page_cursor`.
    """
    if not ad_account_id:
        return _json({"error": "No account ID specified"})

    target_id = ad_set_id or campaign_id or ad_account_id
    endpoint = f"{target_id}/ads"

    params: Dict[str, Any] = {"fields": _AD_FIELDS, "page_size": int(page_size)}
    if page_cursor:
        params["page_cursor"] = page_cursor

    payload = await make_api_request(endpoint, meta_access_token, params)
    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def read_ad(ad_id: str, meta_access_token: Optional[str] = None) -> str:
    """Read a single ad's full metadata, including its preview shareable link."""
    if not ad_id:
        return _json({"error": "No ad ID provided"})

    payload = await make_api_request(
        ad_id,
        meta_access_token,
        {"fields": _AD_FIELDS + ",preview_shareable_link"},
    )
    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def list_ad_previews(
    ad_id: str,
    meta_access_token: Optional[str] = None,
    ad_format: Optional[str] = None,
    locale: Optional[str] = None,
    render_type: Optional[str] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
) -> str:
    """Generate rendered previews of an ad across placements/formats.

    `ad_format` is an AdPreview enum (e.g. MOBILE_FEED_STANDARD,
    INSTAGRAM_STANDARD, FACEBOOK_STORY_MOBILE); if omitted, valid formats are
    probed automatically. Optional `locale`, `render_type`, `width`/`height`.
    """
    if not ad_id:
        return _json({"error": "No ad ID provided"})

    params: Dict[str, Any] = {}
    if ad_format:
        params["ad_format"] = ad_format
    if locale:
        params["locale"] = locale
    if render_type:
        params["render_type"] = render_type
    if width is not None:
        params["width"] = width
    if height is not None:
        params["height"] = height

    payload = await make_api_request(f"{ad_id}/previews", meta_access_token, params)

    if not ad_format and _preview_requires_ad_format(payload):
        attempted_formats: List[str] = []
        for fallback_format in _PREVIEW_FALLBACK_AD_FORMATS:
            attempted_formats.append(fallback_format)
            fallback_params = dict(params)
            fallback_params["ad_format"] = fallback_format
            fallback_payload = await make_api_request(f"{ad_id}/previews", meta_access_token, fallback_params)
            if not (isinstance(fallback_payload, dict) and fallback_payload.get("error")):
                if isinstance(fallback_payload, dict):
                    fallback_payload.setdefault("request_context", {})
                    if isinstance(fallback_payload["request_context"], dict):
                        fallback_payload["request_context"]["ad_format"] = fallback_format
                        fallback_payload["request_context"]["auto_selected"] = True
                return _json(fallback_payload)

        if isinstance(payload.get("error"), dict):
            payload["error"]["attempted_ad_formats"] = attempted_formats

    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def read_ad_creative(ad_creative_id: str, meta_access_token: Optional[str] = None) -> str:
    """Read an ad creative's full spec, including its dynamic_creative_spec and
    degrees_of_freedom_spec when present. Product showcase is
    `degrees_of_freedom_spec.creative_features_spec.product_extensions.enroll_status`.
    `degrees_of_freedom_read` is "ok" when Meta answered (a missing spec then means none is
    stored) or "unavailable" when it couldn't be read: treat that as not confirmed.

    The AI disclosure isn't in the reply. Meta returns `self_ai_disclosure` blank for every
    creative, whatever was sent and whichever tool made it, so it can never confirm or
    refute a declaration. The reply's `ai_disclosure_note` says so in plain words. The only
    place to see whether an ad is declared as AI is the AI box on the ad in Ads Manager.
    """
    if not ad_creative_id:
        return _json({"error": "No creative ID provided"})

    payload = await make_api_request(ad_creative_id, meta_access_token, {"fields": _CREATIVE_FIELDS.replace(",image_urls_for_viewing", "")})

    if isinstance(payload, dict) and payload.get("id"):
        try:
            dynamic_payload = await make_api_request(ad_creative_id, meta_access_token, {"fields": "dynamic_creative_spec"})
            if isinstance(dynamic_payload, dict) and "dynamic_creative_spec" in dynamic_payload:
                payload["dynamic_creative_spec"] = dynamic_payload["dynamic_creative_spec"]
        except Exception:  # noqa: BLE001
            pass
        # Also on its own: where product showcase (product_extensions) and other creative
        # features are stored, so the v27 opt-out can be read back (ADS-158).
        # degrees_of_freedom_read says whether Meta answered, so a failed read is never
        # mistaken for "nothing stored" by an opt-out check.
        dof_read = "unavailable"
        try:
            dof_payload = await make_api_request(ad_creative_id, meta_access_token, {"fields": "degrees_of_freedom_spec"})
            if isinstance(dof_payload, dict) and "error" not in dof_payload:
                dof_read = "ok"
                if "degrees_of_freedom_spec" in dof_payload:
                    payload["degrees_of_freedom_spec"] = dof_payload["degrees_of_freedom_spec"]
        except Exception:  # noqa: BLE001
            pass
        payload["degrees_of_freedom_read"] = dof_read
        # No self_ai_disclosure read-back: it's blank for every creative, so a value here could
        # only be misread as "off" or as a declaration that failed (ADS-213; ADS-128 added it).
        payload["ai_disclosure_note"] = _AI_DISCLOSURE_NOTE

    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def create_ad(
    ad_account_id: str,
    name: str,
    ad_set_id: str,
    ad_creative_id: str,
    status: str = "PAUSED",
    bid_amount: Optional[int] = None,
    tracking_specs: Optional[List[Dict[str, Any]]] = None,
    conversion_domain: Optional[str] = None,
    meta_access_token: Optional[str] = None,
) -> str:
    """Create an ad that pairs an existing ad creative with an ad set.

    Requires an `ad_creative_id` (from create_ad_creative). Defaults to PAUSED
    status. `conversion_domain` is required for some website-conversion ads;
    `bid_amount` and `tracking_specs` are optional.

    `bid_amount` is a whole number in the ad account's minor currency units, as Graph takes
    them: cents for USD, EUR, GBP, CAD, AUD (1000 = 10.00), but whole units for currencies
    without cents such as JPY and KRW (1000 = 1,000 yen). It must be more than 0.
    read_ad_account shows the account's currency.
    """
    status, status_error = status_policy.create_status(status)
    if status_error:
        return _json({"error": status_error})
    if not ad_account_id:
        return _json({"error": "No account ID provided"})
    if not name:
        return _json({"error": "No ad name provided"})
    if not ad_set_id:
        return _json({"error": "No ad set ID provided"})
    if not ad_creative_id:
        return _json({"error": "No creative ID provided"})
    bid_error = money.amount_problem("bid_amount", bid_amount)
    if bid_error:
        return _json({"error": bid_error})

    payload: Dict[str, Any] = {
        "name": name,
        "ad_set_id": ad_set_id,
        "creative": {"ad_creative_id": ad_creative_id},
        "status": status,
    }
    if bid_amount is not None:
        payload["bid_amount"] = str(bid_amount)
    if conversion_domain:
        payload["conversion_domain"] = conversion_domain

    tracking_warning = _validate_tracking_specs(tracking_specs)
    if tracking_warning and tracking_warning.get("error"):
        return _json(tracking_warning)

    encoded_tracking = _build_tracking_specs(tracking_specs)
    if encoded_tracking is not None:
        payload["tracking_specs"] = encoded_tracking

    result = await make_api_request(f"{ad_account_id}/ads", meta_access_token, payload, method="POST")
    if isinstance(result, dict) and tracking_warning and tracking_warning.get("warnings"):
        result["_warning"] = tracking_warning["warnings"]
    return _json(result)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def list_ad_creatives(
    ad_id: str,
    meta_access_token: Optional[str] = None,
    page_cursor: str = "",
) -> str:
    """List the ad creatives attached to an ad, with viewable image URLs extracted."""
    if not ad_id:
        return _json({"error": "No ad ID provided"})

    params: Dict[str, Any] = {"fields": _CREATIVE_FIELDS}
    if page_cursor:
        params["page_cursor"] = page_cursor

    payload = await make_api_request(
        f"{ad_id}/adcreatives",
        meta_access_token,
        params,
    )

    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        for row in payload["data"]:
            if isinstance(row, dict):
                row["image_urls_for_viewing"] = extract_creative_image_urls(row)

    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def read_ad_image(ad_id: str, meta_access_token: Optional[str] = None) -> Image:
    """Fetch and return the primary image of an ad as binary image content."""
    if not ad_id:
        _ad_image_error(str(ad_id), "validation", "No ad ID provided")

    ad_account_id, ad_creative_id = await _get_creative_id_for_ad(ad_id, meta_access_token)

    ad_image_hashes = await _extract_creative_image_hashes(ad_creative_id, meta_access_token)

    image_source_url = None
    if ad_image_hashes:
        image_source_url = await _load_image_url_from_hash(ad_account_id, meta_access_token, ad_image_hashes[0])

    fallback_creatives: Optional[Dict[str, Any]] = None
    if not image_source_url and not ad_image_hashes:
        fallback_creatives = await _load_fallback_creatives(ad_id, meta_access_token)
        fallback_hash = _fallback_creative_image_hash_from_payload(fallback_creatives)
        if fallback_hash:
            image_source_url = await _load_image_url_from_hash(ad_account_id, meta_access_token, fallback_hash)

    if not image_source_url:
        if fallback_creatives is None:
            fallback_creatives = await _load_fallback_creatives(ad_id, meta_access_token)
        image_source_url = _fallback_creative_image_url_from_payload(fallback_creatives)

    if not image_source_url:
        _ad_image_error(ad_id, "extract_image_url", "No image URLs found in creative")

    image_bytes = await download_image(image_source_url)
    if not image_bytes:
        _ad_image_error(ad_id, "download_image", "Failed to download image from creative URL")

    try:
        return _build_image_from_bytes(image_bytes)
    except Exception as exc:  # noqa: BLE001
        _ad_image_error(ad_id, "process_image", f"Error processing image: {exc}")


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def export_ad_image_file(
    ad_id: str,
    meta_access_token: Optional[str] = None,
    output_dir: str = "ad_images",
) -> str:
    """Download an ad's primary image to a local file and return the saved path."""
    if not ad_id:
        return _json({"error": "No ad ID provided"})

    image = await read_ad_image(ad_id=ad_id, meta_access_token=meta_access_token)
    if not isinstance(image, Image):
        return _json({"error": "Unexpected image response type"})

    os.makedirs(output_dir, exist_ok=True)
    file_path = os.path.join(output_dir, f"{ad_id}.jpg")
    with open(file_path, "wb") as handle:
        handle.write(image.data)

    return _json({"filepath": file_path})


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
@meta_api_tool
async def update_ad(
    ad_id: str,
    status: Optional[str] = None,
    bid_amount: Optional[int] = None,
    tracking_specs: Optional[List[Dict[str, Any]]] = None,
    ad_creative_id: Optional[str] = None,
    meta_access_token: Optional[str] = None,
    send_empty: Optional[List[str]] = None,
) -> str:
    """Update an existing ad's status, bid_amount, tracking_specs, or creative.

    `send_empty`: to clear a field, send it empty AND list its name here (an empty value that
    isn't listed changes nothing). This tool can clear: tracking_specs.

    Pass `ad_creative_id` to swap the ad's creative. To change creative *content*
    (text/image/URL), build a new creative with create_ad_creative first, then
    pass its id here.

    `bid_amount` is a whole number in the ad account's minor currency units (cents for USD,
    EUR, GBP, CAD, AUD, so 1000 = 10.00; whole units for JPY, KRW and other currencies without
    cents); read_ad_account shows the account's currency. It must be more than 0 and takes
    effect at once on a running ad.
    """
    status, status_error = status_policy.update_status(status)
    if status_error:
        return _json({"error": status_error})
    if not ad_id:
        return _json({"error": "Ad ID is required"})
    bid_error = money.amount_problem("bid_amount", bid_amount)
    if bid_error:
        return _json({"error": bid_error})
    empty_error = empties.problem(send_empty, ("tracking_specs",), {"tracking_specs": tracking_specs})
    if empty_error:
        return _json({"error": empty_error})

    payload: Dict[str, Any] = {}
    if status is not None:
        payload["status"] = status
    if bid_amount is not None:
        payload["bid_amount"] = str(bid_amount)
    if tracking_specs is not None:
        payload["tracking_specs"] = json.dumps(tracking_specs)
    if ad_creative_id is not None and str(ad_creative_id).strip():
        # Pass a plain dict (matching create_ad) so the shared request pipeline
        # remaps ad_creative_id -> creative_id and JSON-encodes it. Pre-serializing
        # here would hide the inner key from the remapper and send the invalid
        # creative={"ad_creative_id": ...}, which Meta rejects.
        payload["creative"] = {"ad_creative_id": ad_creative_id}

    if not payload:
        return _json({"error": "No update parameters provided (status, bid_amount, tracking_specs, or ad_creative_id)"})

    result = await make_api_request(ad_id, meta_access_token, payload, method="POST")
    if send_empty and isinstance(result, dict) and not result.get("error"):
        result["sent_empty"] = sorted(empties.requested(send_empty))
    return _json(result)


def _infer_image_name_from_url(url: str) -> str:
    basename = os.path.basename((url or "").split("?")[0])
    return basename or "upload.jpg"


def _normalize_uploaded_images_payload(payload: Dict[str, Any], ad_account_id: str, final_name: str) -> Dict[str, Any]:
    images = payload.get("images") if isinstance(payload, dict) else None
    if isinstance(images, dict) and images:
        normalized_images = []
        for hash_key, details in images.items():
            if isinstance(details, dict):
                row = {
                    "hash": details.get("hash") or hash_key,
                    "url": details.get("url"),
                    "width": details.get("width"),
                    "height": details.get("height"),
                    "name": details.get("name"),
                }
            else:
                row = {"hash": hash_key}
            normalized_images.append({k: v for k, v in row.items() if v is not None})

        normalized_images.sort(key=lambda item: item.get("hash", ""))
        primary_hash = normalized_images[0].get("hash") if normalized_images else None
        return {
            "success": True,
            "ad_account_id": ad_account_id,
            "name": final_name,
            "ad_image_hash": primary_hash,
            "images_count": len(normalized_images),
            "images": normalized_images,
        }

    if isinstance(payload, dict) and payload.get("error"):
        return {
            "error": "Failed to upload image",
            "details": payload.get("error"),
            "ad_account_id": ad_account_id,
            "name": final_name,
        }

    return {
        "success": True,
        "ad_account_id": ad_account_id,
        "name": final_name,
        "raw_response": payload,
    }


_IMAGE_HASH = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


async def _copy_ad_image(ad_account_id: str, source_ad_account_id: Any, source_image_hash: Any, token: Optional[str]) -> str:
    """ADS-300, from upstream: Meta copies an image between ad accounts by hash (`copy_from`)."""
    if not source_ad_account_id or not source_image_hash:
        return _json({"error": "Copying needs both 'source_ad_account_id' and 'source_image_hash'."})
    source_digits = _normalize_ad_account_id(str(source_ad_account_id)).removeprefix("act_")
    destination = _normalize_ad_account_id(ad_account_id)
    image_hash = str(source_image_hash).strip()
    if not source_digits.isdigit():
        return _json({"error": "source_ad_account_id must be an ad account ID like act_1234567890 (or just the digits)."})
    if not _IMAGE_HASH.match(image_hash):
        return _json({"error": "source_image_hash must be an image hash from list_ad_images on the source account."})
    if destination == f"act_{source_digits}":
        return _json({"error": "The image is already in that account; use its hash directly."})
    copy_from = json.dumps({"source_account_id": source_digits, "hash": image_hash})
    response = await make_api_request(f"{destination}/adimages", token, {"copy_from": copy_from}, method="POST")
    return _json(_normalize_uploaded_images_payload(response, destination, image_hash))


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def upload_ad_image_asset(
    ad_account_id: str,
    meta_access_token: Optional[str] = None,
    image_file_path: Optional[str] = None,
    image_source_url: Optional[str] = None,
    name: Optional[str] = None,
    source_ad_account_id: Optional[str] = None,
    source_image_hash: Optional[str] = None,
) -> str:
    """Add an image to the account's ad-image library and return its hash.

    Provide exactly one source:
    - `image_file_path`: the image as base64 or a data URL. On a local install it may
      instead be a path relative to the META_MEDIA_ROOT folder (absolute paths and '..'
      are refused, and with no folder set local files are off).
    - `image_source_url`: a public image URL (local installs only).
    - `source_ad_account_id` with `source_image_hash`: copy an image already in another
      ad account you can reach (its hash from list_ad_images). Meta copies it; nothing is
      downloaded or re-encoded.
    The returned image hash is used in creative specs.
    """
    if not ad_account_id:
        return _json({"error": "No account ID provided"})

    copying = bool(source_ad_account_id or source_image_hash)
    sources = sum(1 for given in (image_file_path, image_source_url, copying) if given)
    if sources != 1:
        return _json({
            "error": "Provide exactly one source: 'image_file_path' (base64 or a data URL), "
            "'image_source_url', or 'source_ad_account_id' with 'source_image_hash'."
        })
    if copying:
        return await _copy_ad_image(ad_account_id, source_ad_account_id, source_image_hash, meta_access_token)
    if http_mode.is_enabled() and image_source_url:
        # ADS-51: the server never fetches a caller-chosen URL in HTTP mode.
        return _json({"error": http_mode.UPLOAD_BASE64_ONLY})

    normalized_account_id = _normalize_ad_account_id(ad_account_id)
    encoded_image = ""
    inferred_name = name or ""

    if image_file_path:
        if image_file_path.startswith("data:") and "base64," in image_file_path:
            header, encoded_image = image_file_path.split("base64,", 1)
            encoded_image = encoded_image.strip()
            if not inferred_name:
                mime_type = header[len("data:"):].split(";")[0]
                extension = {
                    "image/png": ".png",
                    "image/jpeg": ".jpg",
                    "image/jpg": ".jpg",
                    "image/webp": ".webp",
                    "image/gif": ".gif",
                }.get(mime_type, ".png")
                inferred_name = f"upload{extension}"
        elif not http_mode.is_enabled() and media_root.looks_like_path(image_file_path):
            # ADS-50: in HTTP mode the host's filesystem is never read; the value is base64.
            # ADS-300: on a local install, only files inside META_MEDIA_ROOT.
            try:
                local_path = media_root.resolve(image_file_path)
            except media_root.MediaRefused as exc:
                return _json({"error": str(exc)})
            try:
                encoded_image = base64.b64encode(image_limits.read_capped(local_path, image_limits.MAX_IMAGE_BYTES)).decode("utf-8")
            except image_limits.ImageRejected:
                return _json({"error": image_limits.TOO_LARGE})
            except OSError:
                return _json({"error": "No readable file at that path under META_MEDIA_ROOT."})
            if not inferred_name:
                inferred_name = os.path.basename(local_path)
        else:
            encoded_image = image_file_path.strip()
            if not inferred_name:
                inferred_name = "upload.png"
        # ADS-62: cap the size, and never send a path that isn't a file to Meta as if it were image bytes.
        try:
            encoded_image = image_limits.decode_base64_image(encoded_image)
        except image_limits.ImageRejected as exc:
            return _json({"error": str(exc)})
    else:
        try:
            image_bytes = await try_multiple_download_methods(image_source_url)
        except Exception as exc:  # noqa: BLE001
            return _json(
                {
                    "error": "Downloading the image from the supplied URL failed.",
                    "reason": "The remote host responded with an error while the image was being fetched.",
                    "image_source_url": image_source_url,
                    "details": str(exc),
                    "suggestions": [
                        "Upload in Ads Manager, copy hash, and use ad_image_hash directly.",
                        "Ensure the URL is public (no login/VPN/IP restriction).",
                        "Move private files to a public CDN URL.",
                    ],
                }
            )

        if not image_bytes:
            return _json(
                {
                    "error": "The image URL could not be opened.",
                    "reason": "The URL is not publicly accessible or returned empty data.",
                    "image_source_url": image_source_url,
                    "suggestions": [
                        "Upload in Ads Manager and reuse image hash.",
                        "Use a public direct image URL.",
                    ],
                }
            )

        encoded_image = base64.b64encode(image_bytes).decode("utf-8")
        if not inferred_name:
            inferred_name = _infer_image_name_from_url(image_source_url)

    final_name = name or inferred_name or "upload.png"

    api_payload = {
        "bytes": encoded_image,
        "name": final_name,
    }

    response = await make_api_request(f"{normalized_account_id}/adimages", meta_access_token, api_payload, method="POST")
    return _json(_normalize_uploaded_images_payload(response, normalized_account_id, final_name))


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def list_ad_images(
    ad_account_id: str,
    meta_access_token: Optional[str] = None,
    page_size: int = 25,
    page_cursor: str = "",
    hashes: Optional[List[str]] = None,
) -> str:
    """List images in the ad account image library."""
    if not ad_account_id:
        return _json({"error": "No account ID provided"})

    normalized_account_id = _normalize_ad_account_id(ad_account_id)
    params: Dict[str, Any] = {
        "fields": "hash,url,width,height,name,status,created_time,updated_time",
        "page_size": int(page_size),
    }
    if page_cursor:
        params["page_cursor"] = page_cursor
    if hashes:
        params["hashes"] = json.dumps([str(item).strip() for item in hashes if str(item).strip()])

    payload = await make_api_request(f"{normalized_account_id}/adimages", meta_access_token, params)
    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def list_ad_videos(
    ad_account_id: str,
    meta_access_token: Optional[str] = None,
    page_size: int = 25,
    page_cursor: str = "",
) -> str:
    """List videos in the ad account video library."""
    if not ad_account_id:
        return _json({"error": "No account ID provided"})

    normalized_account_id = _normalize_ad_account_id(ad_account_id)
    params: Dict[str, Any] = {
        "fields": "id,title,description,source,picture,length,status,created_time,updated_time",
        "page_size": int(page_size),
    }
    if page_cursor:
        params["page_cursor"] = page_cursor

    payload = await make_api_request(f"{normalized_account_id}/advideos", meta_access_token, params)
    return _json(payload)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def upload_ad_video_asset(
    ad_account_id: str,
    meta_access_token: Optional[str] = None,
    video_file_path: Optional[str] = None,
    video_source_url: Optional[str] = None,
    name: Optional[str] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
) -> str:
    """Upload a video to the ad account video library.

    Give `video_source_url` (a public link Meta fetches) or, on a local install,
    `video_file_path` relative to the META_MEDIA_ROOT folder.
    """
    if not ad_account_id:
        return _json({"error": "No account ID provided"})
    if not video_file_path and not video_source_url:
        return _json({"error": "Provide either video_file_path or video_source_url"})
    if http_mode.is_enabled() and video_file_path:
        # ADS-50: no local files in HTTP mode. video_source_url is fetched by Meta, not by this server.
        return _json({"error": http_mode.NO_LOCAL_FILES})

    normalized_account_id = _normalize_ad_account_id(ad_account_id)
    api_payload: Dict[str, Any] = {}
    files: Optional[Dict[str, Any]] = None

    if video_source_url:
        api_payload["file_url"] = video_source_url
    elif video_file_path:
        # ADS-300: on a local install, only files inside META_MEDIA_ROOT, as for images.
        try:
            local_path = media_root.resolve(video_file_path)
        except media_root.MediaRefused as exc:
            return _json({"error": str(exc).replace("image", "video").replace("Image", "Video")})
        # ADS-62: the file is sent in one request, so it's read into memory; cap it first.
        try:
            video_bytes = image_limits.read_capped(local_path, image_limits.MAX_VIDEO_FILE_BYTES)
        except OSError:
            return _json({"error": "No readable file at that path under META_MEDIA_ROOT."})
        except image_limits.ImageRejected:
            return _json(
                {
                    "error": "The video is larger than 1 GB, the most this tool uploads in one request. "
                    "Host it at a public URL and pass video_source_url, so Meta fetches it."
                }
            )
        files = {"source": (os.path.basename(local_path), video_bytes, "video/mp4")}
    else:
        return _json({"error": "video_file_path must be a readable local file path"})

    if name:
        api_payload["name"] = name
    if title:
        api_payload["title"] = title
    if description:
        api_payload["description"] = description

    response = await make_api_request(
        f"{normalized_account_id}/advideos",
        meta_access_token,
        api_payload,
        method="POST",
        files=files,
    )
    if isinstance(response, dict) and response.get("id"):
        return _json(
            {
                "success": True,
                "ad_account_id": normalized_account_id,
                "ad_video_id": response.get("id"),
                "raw_response": response,
            }
        )
    return _json(response)


def _sanitize_instagram_identity(
    instagram_user_id: Optional[str],
    instagram_actor_id: Optional[str],
) -> Tuple[Optional[str], Optional[str]]:
    meta_user_id = str(instagram_user_id).strip() if instagram_user_id else None
    actor_id = str(instagram_actor_id).strip() if instagram_actor_id else None
    if meta_user_id:
        return meta_user_id, None
    return None, actor_id


def _build_simple_image_story_spec(
    facebook_page_id: str,
    ad_image_hash: str,
    link_url: Optional[str],
    primary_text: Optional[str],
    headline_text: Optional[str],
    description_text: Optional[str],
    call_to_action_type: Optional[str],
    lead_form_id: Optional[str],
    display_link: Optional[str] = None,
) -> Dict[str, Any]:
    link_data: Dict[str, Any] = {
        "image_hash": ad_image_hash,
    }
    # Only set `link` when a destination URL exists. Lead-form-only and
    # catalog creatives have no link_url; sending link=null is rejected by Meta.
    if link_url:
        link_data["link"] = link_url

    if primary_text:
        link_data["message"] = primary_text
    if headline_text:
        link_data["name"] = headline_text
    if description_text:
        link_data["description"] = description_text
    if display_link:
        link_data["caption"] = display_link
    if call_to_action_type:
        cta: Dict[str, Any] = {"type": call_to_action_type}
        if lead_form_id:
            cta["value"] = {"lead_gen_form_id": lead_form_id}
        link_data["call_to_action"] = cta

    return {
        "page_id": facebook_page_id,
        "link_data": link_data,
    }


def _build_simple_video_story_spec(
    facebook_page_id: str,
    ad_video_id: str,
    link_url: Optional[str],
    primary_text: Optional[str],
    headline_text: Optional[str],
    thumbnail_url: Optional[str],
    call_to_action_type: Optional[str],
    lead_form_id: Optional[str],
    description_text: Optional[str] = None,
    display_link: Optional[str] = None,
) -> Dict[str, Any]:
    video_data: Dict[str, Any] = {"video_id": ad_video_id}
    if description_text:
        video_data["link_description"] = description_text
    if thumbnail_url:
        video_data["image_url"] = thumbnail_url
    if primary_text:
        video_data["message"] = primary_text
    if headline_text:
        video_data["title"] = headline_text

    cta_value: Dict[str, Any] = {}
    if link_url:
        cta_value["link"] = link_url
    if display_link:
        cta_value["link_caption"] = display_link
    if lead_form_id:
        cta_value["lead_gen_form_id"] = lead_form_id

    cta_type = call_to_action_type or ("LEARN_MORE" if link_url else None)
    if cta_type:
        cta_payload: Dict[str, Any] = {"type": cta_type}
        if cta_value:
            cta_payload["value"] = cta_value
        video_data["call_to_action"] = cta_payload

    return {
        "page_id": facebook_page_id,
        "video_data": video_data,
    }


def _build_asset_feed_spec_payload(
    link_url: Optional[str],
    normalized_assets: Dict[str, Any],
    ad_image_hash: Optional[str],
    ad_image_hashes: Optional[List[str]],
    ad_video_id: Optional[str],
    thumbnail_url: Optional[str],
    optimization_type: Optional[str],
    ad_formats: Optional[List[str]],
    call_to_action_type: Optional[str],
    asset_customization_rules: Optional[List[Dict[str, Any]]],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    has_video = bool(ad_video_id)
    image_pool = [{"hash": h} for h in (ad_image_hashes or [])]
    if not has_video and not image_pool and ad_image_hash:
        image_pool = [{"hash": ad_image_hash}]

    if asset_customization_rules and image_pool and not has_video:
        asset_customization_rules, image_pool = _translate_asset_customization_rules(asset_customization_rules, image_pool)

    feed: Dict[str, Any] = {
        "link_urls": [{"website_url": link_url}],
        "ad_formats": _resolve_default_ad_formats(ad_formats, optimization_type, has_video, bool(ad_image_hashes)),
    }
    if optimization_type:
        feed["optimization_type"] = optimization_type

    if has_video:
        video_entry = {"video_id": ad_video_id}
        if thumbnail_url:
            video_entry["thumbnail_url"] = thumbnail_url
        feed["videos"] = [video_entry]
    else:
        feed["images"] = image_pool

    if normalized_assets["headline_variants"]:
        feed["titles"] = _asset_text_entries(normalized_assets["headline_variants"])
    if normalized_assets["description_variants"]:
        feed["descriptions"] = _asset_text_entries(normalized_assets["description_variants"])
    if normalized_assets["primary_text_variants"]:
        feed["bodies"] = _asset_text_entries(normalized_assets["primary_text_variants"])
    if call_to_action_type:
        feed["call_to_action_types"] = [call_to_action_type]
    if asset_customization_rules:
        feed["asset_customization_rules"] = asset_customization_rules

    if has_video:
        story_spec = {
            "page_id": None,  # filled by caller
            "video_data": {
                "video_id": ad_video_id,
                **({"image_url": thumbnail_url} if thumbnail_url else {}),
            },
        }
    else:
        story_spec = {
            "page_id": None,
        }

    return feed, story_spec


async def _resolve_page_id_for_creative(
    ad_account_id: str,
    meta_access_token: str,
    facebook_page_id: Optional[str],
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """The Page the ad will run under (ADS-58).

    Given: used as is. Omitted: used only when the token can see exactly one Page. With
    more than one, nothing is guessed: picking the first of me/accounts ran a client's ad
    under the wrong Page when one token manages several clients. The reply lists them.
    """
    if facebook_page_id:
        return str(facebook_page_id).strip(), None

    try:
        discovery = await _collect_account_page_candidates(ad_account_id, meta_access_token)
    except Exception as exc:  # noqa: BLE001
        discovery = {"pages": [], "failures": [{"source": "page discovery", "reason": type(exc).__name__}]}
    pages = [p for p in discovery.get("pages", []) if not p.get("error")]
    failures = discovery.get("failures") or []
    # Only when every source answered: one Page seen while another source failed is "one we
    # could see", not "the only one" (Errata, ADS-58 r2).
    if len(pages) == 1 and not failures:
        return str(pages[0]["id"]), None
    listed = [
        {"facebook_page_id": p.get("id"), "name": p.get("name", "Unknown"), "found_via": p.get("source")}
        for p in pages[:20]
    ]
    if failures:
        return None, {
            "error": (
                "facebook_page_id was left out, and not every place Pages are listed could be read just now, so the "
                "connector won't pick one. Nothing was created. Pass facebook_page_id."
            ),
            "pages": listed,
            "unreadable_sources": [f.get("source") for f in failures],
        }
    if not pages:
        return None, {
            "error": "facebook_page_id was left out and no Facebook Page could be found for this account. Nothing was created.",
            "suggestions": [
                "Use list_account_pages to see the Pages this token can use.",
                "Pass facebook_page_id: the Page the ad should run under.",
            ],
        }
    return None, {
        "error": (
            f"facebook_page_id was left out and this token can use {len(pages)} Pages, so the connector won't guess "
            "which one the ad should run under. Nothing was created. Pass facebook_page_id."
        ),
        "pages": listed,
    }


# ADS-41: from Graph v27, Meta may turn Product showcase on for a new creative that doesn't
# say, adding catalog products it thinks match. A book ad never gets products bolted on
# unless the caller asks (Malorie, Nov 8): unless the caller set product_extensions, opt out.
_PRODUCT_SHOWCASE_DEFAULT_FROM = 27


def _opt_out_of_product_showcase(creative_payload: Dict[str, Any]) -> Optional[str]:
    """Add product_extensions OPT_OUT unless the caller chose. Returns what was sent, if this added it."""
    if graph_major() < _PRODUCT_SHOWCASE_DEFAULT_FROM:
        return None
    dof = creative_payload.get("degrees_of_freedom_spec")
    dof = dict(dof) if isinstance(dof, dict) else {}
    features = dof.get("creative_features_spec")
    features = dict(features) if isinstance(features, dict) else {}
    if "product_extensions" in features:
        return None
    features["product_extensions"] = {"enroll_status": "OPT_OUT"}
    dof["creative_features_spec"] = features
    creative_payload["degrees_of_freedom_spec"] = dof
    return "OPT_OUT"


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
@meta_api_tool
async def create_ad_creative(
    ad_account_id: str,
    ad_image_hash: Optional[str] = None,
    meta_access_token: Optional[str] = None,
    name: Optional[str] = None,
    facebook_page_id: Optional[str] = None,
    link_url: Optional[str] = None,
    primary_text: Optional[str] = None,
    primary_text_variants: Optional[List[str]] = None,
    headline_text: Optional[str] = None,
    headline_variants: Optional[List[str]] = None,
    description_text: Optional[str] = None,
    description_variants: Optional[List[str]] = None,
    ad_image_hashes: Optional[List[str]] = None,
    ad_video_id: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    optimization_type: Optional[str] = None,
    dynamic_creative_spec: Optional[Dict[str, Any]] = None,
    call_to_action_type: Optional[str] = None,
    lead_form_id: Optional[str] = None,
    instagram_user_id: Optional[str] = None,
    threads_user_id: Optional[str] = None,
    ad_formats: Optional[List[str]] = None,
    asset_customization_rules: Optional[List[Dict[str, Any]]] = None,
    destination_spec: Optional[Dict[str, Any]] = None,
    degrees_of_freedom_spec: Optional[Dict[str, Any]] = None,
    creative_features_spec: Optional[Dict[str, Any]] = None,
    carousel_cards: Optional[List[Dict[str, Any]]] = None,
    product_set_id: Optional[str] = None,
    url_tags: Optional[str] = None,
    display_link: Optional[str] = None,
    self_ai_disclosure: Optional[str] = None,
) -> str:
    """Create an ad creative.

    AI disclosure:
      * `self_ai_disclosure` — this server can't declare AI-made media. Meta accepts
        "OPT_IN" through the API without an error and then drops it, so the ad would run
        with the AI box off. "OPT_IN" is therefore refused before anything is created. To
        declare an ad as AI, make the creative through Meta's own connector, or build it
        here without OPT_IN and have the author tick the AI box on the ad in Ads Manager.
        Whether to declare is the advertiser's decision: ask them, and never guess.
        "OPT_OUT" is accepted and sent, but it changes nothing: leaving the field out
        declares nothing too. The reply's `self_ai_disclosure_sent` echoes what was sent.
        No tool can read the disclosure back (see read_ad_creative).

    Identity fields:
      * `facebook_page_id` — the Page the ad runs under. Give it. If it's left out it is
        filled in only when every place Pages are listed answered and they show exactly
        one Page; otherwise the call is refused and the reply lists what it found (use
        list_account_pages to see them first). A token without business_management, such
        as the hosted connector's, can't read the business Page lists, so there the Page is
        never filled in: always pass facebook_page_id.
        The reply's `facebook_page_id_used` says which Page was used.
      * `instagram_user_id` — required for IG delivery (`instagram_actor_id`
        deprecated all-versions Sep 9, 2025).
      * `threads_user_id` — required for Threads delivery; obtain via
        `get_threads_account` / `create_threads_account`.

    Spec fields (v24.0+ creative AI):
      * `destination_spec` — Website Destination Optimization (Meta picks the
        best landing page).
      * `degrees_of_freedom_spec` — pair with `optimization_type='DEGREES_OF_FREEDOM'`
        to enable Meta-side asset combinatorics.
      * `creative_features_spec` — Standard Enhancements / AI Sandbox creative
        toggles (image expansion, text variations, etc.).

    Single image and video creatives:
      * `display_link` — the display URL shown under the ad (e.g.
        "example.com/shop"); sent as `link_data.caption` for images and
        `call_to_action.value.link_caption` for videos.
      * `description_text` — sent as `link_data.description` for images and
        `video_data.link_description` for videos.
    """
    if not ad_account_id:
        return _json({"error": "No account ID provided"})

    disclosure = None
    if self_ai_disclosure is not None:
        disclosure = str(self_ai_disclosure).strip().upper()
        if disclosure == "OPT_IN":
            return _json({"error": _AI_DISCLOSURE_REFUSED, "provided": self_ai_disclosure})
        if disclosure != "OPT_OUT":
            return _json({
                "error": (
                    'self_ai_disclosure can only be "OPT_OUT" (which changes nothing) or left out. '
                    "Nothing was created."
                ),
                "provided": self_ai_disclosure,
            })

    ad_image_hashes = _normalize_list_argument(ad_image_hashes)
    primary_text_variants = _normalize_list_argument(primary_text_variants)
    headline_variants = _normalize_list_argument(headline_variants)
    description_variants = _normalize_list_argument(description_variants)
    ad_formats = _normalize_list_argument(ad_formats)
    asset_customization_rules = _normalize_list_argument(asset_customization_rules)

    carousel_cards = _normalize_list_argument(carousel_cards) or []

    if carousel_cards:
        if not link_url and not lead_form_id:
            return _json({"error": "link_url or lead_form_id is required for carousel creatives"})
    else:
        if not product_set_id:
            media_error = _ensure_single_media_choice(ad_image_hash, ad_image_hashes, ad_video_id)
            if media_error:
                return _json({"error": media_error})

    if ad_image_hashes and len(ad_image_hashes) > 10:
        return _json({"error": "Maximum 10 image hashes allowed for FLEX creatives"})

    if thumbnail_url and not ad_video_id:
        return _json({"error": "thumbnail_url can only be used with ad_video_id"})

    if optimization_type and optimization_type != "DEGREES_OF_FREEDOM":
        return _json({"error": f"Invalid optimization_type '{optimization_type}'. Only 'DEGREES_OF_FREEDOM' is supported."})

    normalized_lists_error, normalized_assets = _normalize_flexible_asset_lists(
        primary_text,
        primary_text_variants,
        headline_text,
        headline_variants,
        description_text,
        description_variants,
    )
    if normalized_lists_error:
        return _json(normalized_lists_error)

    if not link_url and not lead_form_id and not product_set_id:
        return _json(
            {
                "error": "No link_url provided. A destination URL is required for ad creatives (unless using lead_form_id or product_set_id)."
            }
        )

    if ad_video_id and not thumbnail_url:
        try:
            thumbnail_url = await _fetch_video_thumbnail(ad_video_id, meta_access_token)
        except Exception:  # noqa: BLE001
            pass

    normalized_account_id = _normalize_ad_account_id(ad_account_id)
    final_name = name or f"Creative {int(time.time())}"

    resolved_page_id, page_error = await _resolve_page_id_for_creative(normalized_account_id, meta_access_token, facebook_page_id)
    if page_error:
        return _json(page_error)

    resolved_instagram_user_id, resolved_instagram_actor_id = _sanitize_instagram_identity(
        instagram_user_id,
        None,
    )

    use_asset_feed = bool(
        primary_text_variants or headline_variants or description_variants or ad_image_hashes or optimization_type
    )

    creative_payload: Dict[str, Any] = {"name": final_name}
    if disclosure:
        creative_payload["self_ai_disclosure"] = disclosure
    if url_tags:
        creative_payload["url_tags"] = url_tags
    if product_set_id:
        creative_payload["product_set_id"] = str(product_set_id).strip()

    if carousel_cards:
        creative_payload["object_story_spec"] = _build_carousel_story_spec(
            facebook_page_id=resolved_page_id,
            carousel_cards=carousel_cards,
            primary_text=primary_text,
            link_url=link_url,
        )
        if not ad_formats:
            ad_formats = ["CAROUSEL"]
    elif use_asset_feed:
        feed, story_spec = _build_asset_feed_spec_payload(
            link_url=link_url,
            normalized_assets=normalized_assets,
            ad_image_hash=ad_image_hash,
            ad_image_hashes=ad_image_hashes,
            ad_video_id=ad_video_id,
            thumbnail_url=thumbnail_url,
            optimization_type=optimization_type,
            ad_formats=ad_formats,
            call_to_action_type=call_to_action_type,
            asset_customization_rules=asset_customization_rules,
        )
        story_spec["page_id"] = resolved_page_id
        creative_payload["asset_feed_spec"] = feed
        creative_payload["object_story_spec"] = story_spec
    else:
        if ad_video_id:
            creative_payload["object_story_spec"] = _build_simple_video_story_spec(
                facebook_page_id=resolved_page_id,
                ad_video_id=ad_video_id,
                link_url=link_url,
                primary_text=primary_text,
                headline_text=headline_text,
                thumbnail_url=thumbnail_url,
                call_to_action_type=call_to_action_type,
                lead_form_id=lead_form_id,
                description_text=description_text,
                display_link=display_link,
            )
        else:
            creative_payload["object_story_spec"] = _build_simple_image_story_spec(
                facebook_page_id=resolved_page_id,
                ad_image_hash=ad_image_hash,
                link_url=link_url,
                primary_text=primary_text,
                headline_text=headline_text,
                description_text=description_text,
                call_to_action_type=call_to_action_type,
                lead_form_id=lead_form_id,
                display_link=display_link,
            )

    if product_set_id and not carousel_cards:
        story_spec = creative_payload.setdefault("object_story_spec", {"page_id": resolved_page_id})
        if "template_data" not in story_spec:
            story_spec["template_data"] = {
                "link": link_url,
                "message": primary_text,
                "name": headline_text,
                "description": description_text,
            }

    if dynamic_creative_spec:
        creative_payload["dynamic_creative_spec"] = dynamic_creative_spec
    if destination_spec:
        creative_payload["destination_spec"] = destination_spec
    if degrees_of_freedom_spec:
        creative_payload["degrees_of_freedom_spec"] = degrees_of_freedom_spec
    product_showcase_sent = _opt_out_of_product_showcase(creative_payload)
    if creative_features_spec:
        creative_payload["creative_features_spec"] = creative_features_spec

    if resolved_instagram_user_id:
        creative_payload["object_story_spec"]["instagram_user_id"] = resolved_instagram_user_id
    elif resolved_instagram_actor_id:
        creative_payload["object_story_spec"]["instagram_actor_id"] = resolved_instagram_actor_id

    if threads_user_id:
        creative_payload["object_story_spec"]["threads_user_id"] = str(threads_user_id).strip()

    creation_result = await make_api_request(f"{normalized_account_id}/adcreatives", meta_access_token, creative_payload, method="POST")

    if (resolved_instagram_user_id or resolved_instagram_actor_id) and isinstance(creation_result, dict) and creation_result.get("error"):
        details = creation_result.get("error", {}).get("details", {})
        inner = details.get("error", {}) if isinstance(details, dict) else {}
        message_text = ""
        if isinstance(inner, dict):
            message_text = inner.get("message", "") or inner.get("primary_text", "")
        lowered = message_text.lower()
        if "valid instagram account id" in lowered or "instagram_actor_id" in lowered or "instagram_user_id" in lowered:
            return _json(
                {
                    "error": "Instagram account not authorized for advertising",
                    "explanation": "The Meta API rejected the Instagram identity field in object_story_spec.",
                    "fix": "Reconnect the Facebook account and retry with refreshed permissions.",
                    "instagram_user_id": resolved_instagram_user_id,
                    "instagram_actor_id": resolved_instagram_actor_id,
                    "meta_error": message_text,
                }
            )

    if isinstance(creation_result, dict) and creation_result.get("id"):
        ad_creative_id = creation_result["id"]
        details = await make_api_request(ad_creative_id, meta_access_token, {"fields": _CREATIVE_FIELDS.replace(",image_urls_for_viewing", "")})
        return _json({
            "success": True,
            "ad_creative_id": ad_creative_id,
            # Always say which Page the ad runs under (ADS-58).
            "facebook_page_id_used": resolved_page_id,
            "self_ai_disclosure_sent": disclosure,
            **({"product_showcase_sent": product_showcase_sent} if product_showcase_sent else {}),
            "details": details,
        })

    return _json(creation_result if isinstance(creation_result, dict) else {"data": creation_result})


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
@meta_api_tool
async def update_ad_creative(
    ad_creative_id: str,
    meta_access_token: Optional[str] = None,
    name: Optional[str] = None,
    primary_text: Optional[str] = None,
    primary_text_variants: Optional[List[str]] = None,
    headline_text: Optional[str] = None,
    headline_variants: Optional[List[str]] = None,
    description_text: Optional[str] = None,
    description_variants: Optional[List[str]] = None,
    optimization_type: Optional[str] = None,
    dynamic_creative_spec: Optional[Dict[str, Any]] = None,
    call_to_action_type: Optional[str] = None,
    lead_form_id: Optional[str] = None,
    ad_formats: Optional[List[str]] = None,
    destination_spec: Optional[Dict[str, Any]] = None,
    degrees_of_freedom_spec: Optional[Dict[str, Any]] = None,
    creative_features_spec: Optional[Dict[str, Any]] = None,
) -> str:
    """Update mutable fields on an ad creative (name, optimization, dynamic spec).

    Meta treats creative *content* (text/image/link) as immutable after creation;
    this tool rejects content-field edits and surfaces Meta's immutability error.
    The AI disclosure (`self_ai_disclosure`) can't be set or changed here, and this server
    can't declare AI media at all: Meta drops "OPT_IN" sent through the API. To declare an
    ad as AI, make the creative through Meta's own connector, or have the author tick the
    AI box on the ad in Ads Manager.
    Use it for name, optimization_type, dynamic_creative_spec, and related specs.
    """
    if not ad_creative_id:
        return _json({"error": "No creative ID provided"})

    primary_text_variants = _normalize_list_argument(primary_text_variants)
    headline_variants = _normalize_list_argument(headline_variants)
    description_variants = _normalize_list_argument(description_variants)
    ad_formats = _normalize_list_argument(ad_formats)

    attempted_content_fields = [
        field
        for field, value in {
            "primary_text": primary_text,
            "primary_text_variants": primary_text_variants,
            "headline_text": headline_text,
            "headline_variants": headline_variants,
            "description_text": description_text,
            "description_variants": description_variants,
            "call_to_action_type": call_to_action_type,
            "lead_form_id": lead_form_id,
        }.items()
        if value is not None
    ]

    if attempted_content_fields:
        return _json(
            {
                "error": "Content updates are not allowed on existing creatives",
                "explanation": (
                    "The Meta API does not allow updating content fields (primary_text, headline_text, description_text, CTA, image, video, URL) "
                    "on existing creatives."
                ),
                "workaround": (
                    "Create a new creative via create_ad_creative, then call update_ad with the new ad_creative_id."
                ),
                "ad_creative_id": ad_creative_id,
                "attempted_content_fields": attempted_content_fields,
            }
        )

    if optimization_type and optimization_type != "DEGREES_OF_FREEDOM":
        return _json({"error": f"Invalid optimization_type '{optimization_type}'. Only 'DEGREES_OF_FREEDOM' is supported."})

    update_payload: Dict[str, Any] = {}
    if name:
        update_payload["name"] = name

    # asset_feed_spec REPLACES the creative's feed, so it is sent only when the caller asked
    # to change the feed itself (ad_formats or optimization_type), never as a side effect of
    # a dynamic_creative_spec edit (ADS-61).
    if optimization_type or ad_formats:
        resolved_update_formats = list(ad_formats) if ad_formats else (
            ["AUTOMATIC_FORMAT"] if optimization_type == "DEGREES_OF_FREEDOM" else ["SINGLE_IMAGE"]
        )
        feed: Dict[str, Any] = {
            "ad_formats": resolved_update_formats,
        }
        if optimization_type:
            feed["optimization_type"] = optimization_type
        update_payload["asset_feed_spec"] = feed

    if dynamic_creative_spec:
        update_payload["dynamic_creative_spec"] = dynamic_creative_spec
    if destination_spec:
        update_payload["destination_spec"] = destination_spec
    if degrees_of_freedom_spec:
        update_payload["degrees_of_freedom_spec"] = degrees_of_freedom_spec
    if creative_features_spec:
        update_payload["creative_features_spec"] = creative_features_spec

    if not update_payload:
        return _json({"error": "No update parameters provided"})

    try:
        result = await make_api_request(ad_creative_id, meta_access_token, update_payload, method="POST")
    except Exception as exc:  # noqa: BLE001
        return _json(
            {
                "error": "The ad creative update did not succeed",
                "details": str(exc),
                "update_data_sent": update_payload,
            }
        )

    if isinstance(result, dict) and result.get("id"):
        details = await make_api_request(
            ad_creative_id,
            meta_access_token,
            {
                "fields": (
                    "id,name,status,thumbnail_url,image_url,image_hash,object_story_spec,"
                    "url_tags,link_url,dynamic_creative_spec"
                )
            },
        )
        return _json({"success": True, "ad_creative_id": ad_creative_id, "details": details})

    error_obj = result.get("error", {}) if isinstance(result, dict) else {}
    details = error_obj.get("details", {}) if isinstance(error_obj, dict) else {}
    inner = details.get("error", {}) if isinstance(details, dict) else {}
    error_subcode = inner.get("error_subcode") if isinstance(inner, dict) else error_obj.get("error_subcode")

    if error_subcode == 1815573:
        return _json(
            {
                "error": "Content updates are not allowed on existing creatives",
                "explanation": (
                    "The Meta API does not allow updating content fields (primary_text, headline_text, description_text, CTA, image, video, URL) "
                    "on existing creatives."
                ),
                "workaround": (
                    "Create a new creative via create_ad_creative, then call update_ad with the new ad_creative_id."
                ),
                "ad_creative_id": ad_creative_id,
                "attempted_updates": update_payload,
            }
        )

    return _json(result if isinstance(result, dict) else {"data": result})


def _graph_failed(payload: Any) -> bool:
    """make_api_request returns Graph errors as {"error": ...} dicts instead of raising."""
    return not isinstance(payload, dict) or bool(payload.get("error"))


def _graph_failure_reason(payload: Any) -> str:
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        inner = (err.get("details") or {}).get("error") if isinstance(err.get("details"), dict) else None
        code = (inner or err).get("code") if isinstance(inner or err, dict) else None
        return f"Graph error{f' {code}' if code is not None else ''}: {str(err.get('message', ''))[:120]}"
    return "unexpected reply"


async def _collect_account_page_candidates(ad_account_id: str, meta_access_token: str) -> Dict[str, Any]:
    normalized_account_id = _normalize_ad_account_id(ad_account_id)
    pages: List[Dict[str, Any]] = []
    failures: List[Dict[str, str]] = []
    notes: List[Dict[str, str]] = []
    seen_ids: set = set()

    def add_candidate(page: Dict[str, Any], source: str, confidence: str) -> None:
        if not isinstance(page, dict):
            return
        facebook_page_id = str(page.get("id", "")).strip()
        if not facebook_page_id or facebook_page_id in seen_ids:
            return
        candidate = dict(page)
        candidate["id"] = facebook_page_id
        candidate["source"] = source
        candidate["confidence"] = confidence
        pages.append(candidate)
        seen_ids.add(facebook_page_id)

    async def add_page_by_id(facebook_page_id: str, source: str, confidence: str) -> None:
        normalized = str(facebook_page_id).strip()
        if not normalized or normalized in seen_ids:
            return
        try:
            payload = await make_api_request(normalized, meta_access_token, {"fields": _PAGE_FIELDS})
            if isinstance(payload, dict) and payload.get("id"):
                add_candidate(payload, source, confidence)
            else:
                add_candidate({"id": normalized, "name": "Unknown", "error": "Page details not accessible"}, source, confidence)
        except Exception as exc:  # noqa: BLE001
            add_candidate({"id": normalized, "name": "Unknown", "error": f"Failed to get page details: {exc}"}, source, confidence)

    def add_failure(source: str, reason: str) -> None:
        failures.append({"source": source, "reason": reason})

    try:
        payload = await make_api_request("me/accounts", meta_access_token, {"fields": _PAGE_FIELDS, "page_size": 200})
        if _graph_failed(payload):
            add_failure("me/accounts", _graph_failure_reason(payload))
        for row in payload.get("data", []) if isinstance(payload, dict) else []:
            add_candidate(row, "me/accounts", "primary_documented")
    except Exception as exc:  # noqa: BLE001
        add_failure("me/accounts", str(exc))

    try:
        account_payload = await make_api_request(normalized_account_id, meta_access_token, {"fields": "business{id,name}"})
        if _graph_failed(account_payload):
            add_failure("ad_account/business", _graph_failure_reason(account_payload))
        business = account_payload.get("business") if isinstance(account_payload, dict) else None
        business_id = None
        if isinstance(business, dict):
            business_id = business.get("id")
        elif isinstance(business, (str, int)):
            business_id = str(business)

        if business_id:
            owned_payload = await make_api_request(
                f"{business_id}/owned_pages",
                meta_access_token,
                {"fields": _PAGE_FIELDS, "page_size": 200},
            )
            if _graph_failed(owned_payload):
                add_failure("business/owned_pages", _graph_failure_reason(owned_payload))
            for row in owned_payload.get("data", []) if isinstance(owned_payload, dict) else []:
                add_candidate(row, "business/owned_pages", "primary_documented")
        else:
            # Not a failure: the account simply has no business, so there are no owned pages to miss.
            notes.append({"source": "business/owned_pages", "note": "Ad account is not linked to a business object"})
    except Exception as exc:  # noqa: BLE001
        add_failure("business/owned_pages", str(exc))

    for source, edge in (
        ("ad_account/client_pages", f"{normalized_account_id}/client_pages"),
        ("ad_account/assigned_pages", f"{normalized_account_id}/assigned_pages"),
    ):
        try:
            payload = await make_api_request(edge, meta_access_token, {"fields": _PAGE_FIELDS, "page_size": 200})
            if _graph_failed(payload):
                add_failure(source, _graph_failure_reason(payload))
            for row in payload.get("data", []) if isinstance(payload, dict) else []:
                add_candidate(row, source, "secondary_fallback")
        except Exception as exc:  # noqa: BLE001
            add_failure(source, str(exc))

    try:
        ads_payload = await make_api_request(
            f"{normalized_account_id}/ads",
            meta_access_token,
            {"fields": "id,tracking_specs", "page_size": 100},
        )
        if _graph_failed(ads_payload):
            add_failure("ads/tracking_specs", _graph_failure_reason(ads_payload))
        tracking_ids: set = set()
        for ad in ads_payload.get("data", []) if isinstance(ads_payload, dict) else []:
            specs = ad.get("tracking_specs", []) if isinstance(ad, dict) else []
            if not isinstance(specs, list):
                continue
            for spec in specs:
                page_values = spec.get("page") if isinstance(spec, dict) else None
                if isinstance(page_values, list):
                    for raw_id in page_values:
                        facebook_page_id = str(raw_id).strip()
                        if facebook_page_id.isdigit():
                            tracking_ids.add(facebook_page_id)
        for facebook_page_id in sorted(tracking_ids):
            await add_page_by_id(facebook_page_id, "ads/tracking_specs", "secondary_fallback")
    except Exception as exc:  # noqa: BLE001
        add_failure("ads/tracking_specs", str(exc))

    try:
        creative_payload = await make_api_request(
            f"{normalized_account_id}/adcreatives",
            meta_access_token,
            {"fields": "id,object_story_spec", "page_size": 100},
        )
        if _graph_failed(creative_payload):
            add_failure("adcreatives/object_story_spec", _graph_failure_reason(creative_payload))
        story_ids: set = set()
        for creative in creative_payload.get("data", []) if isinstance(creative_payload, dict) else []:
            if not isinstance(creative, dict):
                continue
            story = creative.get("object_story_spec")
            if isinstance(story, dict):
                facebook_page_id = str(story.get("page_id") or story.get("facebook_page_id", "")).strip()
                if facebook_page_id.isdigit():
                    story_ids.add(facebook_page_id)
        for facebook_page_id in sorted(story_ids):
            await add_page_by_id(facebook_page_id, "adcreatives/object_story_spec", "secondary_fallback")
    except Exception as exc:  # noqa: BLE001
        add_failure("adcreatives/object_story_spec", str(exc))

    source_counts = {
        "primary_documented": sum(1 for page in pages if page.get("confidence") == "primary_documented"),
        "secondary_fallback": sum(1 for page in pages if page.get("confidence") == "secondary_fallback"),
    }

    return {
        "pages": pages,
        "failures": failures,
        "notes": notes,
        "source_counts": source_counts,
    }


async def _discover_pages_for_account(ad_account_id: str, meta_access_token: str) -> dict:
    try:
        discovery = await _collect_account_page_candidates(ad_account_id, meta_access_token)
        candidates = discovery.get("pages", [])
        if candidates:
            selected = next(
                (page for page in candidates if page.get("confidence") == "primary_documented"),
                candidates[0],
            )
            return {
                "success": True,
                "facebook_page_id": selected.get("id"),
                "page_name": selected.get("name", "Unknown"),
                "source": selected.get("source"),
                "confidence": selected.get("confidence"),
                "total_candidates": len(candidates),
                "note": (
                    "Selected from documented primary page edges."
                    if selected.get("confidence") == "primary_documented"
                    else "Primary documented edges returned no pages; using secondary fallback edge."
                ),
            }

        return {
            "success": False,
            "message": "Could not discover a usable Facebook Page on this account",
            "failed_sources": discovery.get("failures", []),
            "note": "Use list_account_pages for full diagnostics or provide facebook_page_id manually.",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "success": False,
            "message": f"Error during page discovery: {exc}",
        }


async def _search_pages_core(meta_access_token: str, ad_account_id: str, query: str = None) -> str:
    normalized_account_id = _normalize_ad_account_id(ad_account_id)

    try:
        discovery = await _collect_account_page_candidates(normalized_account_id, meta_access_token)
        pages = discovery.get("pages", [])
        if not pages:
            return _json(
                {
                    "data": [],
                    "message": "This account has no Facebook Pages available",
                    "failed_sources": discovery.get("failures", []),
                }
            )

        if query:
            token = str(query).strip().lower()
            filtered = [page for page in pages if token in str(page.get("name", "")).lower()]
            return _json(
                {
                    "data": filtered,
                    "query": query,
                    "total_found": len(filtered),
                    "total_available": len(pages),
                }
            )

        return _json(
            {
                "data": pages,
                "total_available": len(pages),
                "source_counts": discovery.get("source_counts", {}),
                "note": "Use query to filter pages by name.",
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _json({"error": "Failed to search pages by name", "details": str(exc)})


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def search_pages(
    ad_account_id: str,
    meta_access_token: Optional[str] = None,
    query: Optional[str] = None,
) -> str:
    """Search Facebook Pages the account can advertise with, by name/keyword."""
    if not ad_account_id:
        return _json({"error": "No account ID provided"})
    return await _search_pages_core(meta_access_token, ad_account_id, query)


@mcp_server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
@meta_api_tool
async def list_account_pages(ad_account_id: str, meta_access_token: Optional[str] = None) -> str:
    """List the Facebook Pages connected to / promotable by this ad account."""
    if not ad_account_id:
        return _json({"error": "No account ID provided"})

    if ad_account_id == "me":
        try:
            payload = await make_api_request("me/accounts", meta_access_token, {"fields": _PAGE_FIELDS, "page_size": 200})
            if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                for page in payload["data"]:
                    if isinstance(page, dict):
                        page["source"] = "me/accounts"
                        page["confidence"] = "primary_documented"
            return _json(payload)
        except Exception as exc:  # noqa: BLE001
            return _json({"error": "Failed to get user pages", "details": str(exc)})

    normalized_account_id = _normalize_ad_account_id(ad_account_id)

    try:
        discovery = await _collect_account_page_candidates(normalized_account_id, meta_access_token)
        pages = discovery.get("pages", [])
        if pages:
            return _json(
                {
                    "data": pages,
                    "total_pages_found": len(pages),
                    "source_counts": discovery.get("source_counts", {}),
                    "failed_sources": discovery.get("failures", []),
                }
            )

        return _json(
            {
                "data": [],
                "message": "No Facebook Page is linked to this ad account",
                "source_counts": discovery.get("source_counts", {}),
                "failed_sources": discovery.get("failures", []),
                "suggestion": (
                    "Connect a Facebook page to this ad account or provide facebook_page_id manually. "
                    "Primary documented edges were checked before fallbacks."
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001
        return _json({"error": "Failed to get account pages", "details": str(exc)})
