from __future__ import annotations

from collections.abc import Mapping
import json


# Product sync's default metafield namespace. A metafield in another
# namespace is addressed as "<namespace>.<key>" (Shopify keys cannot contain
# a dot), so a bare key keeps meaning custom.<key> for every existing caller.
METAFIELD_NAMESPACE = "custom"
# Namespaces the product sync form reads back from an existing product.
PRODUCT_SYNC_METAFIELD_NAMESPACES = ("custom", "measurements")
DEFAULT_CREATE_PRODUCT_STATUS = "DRAFT"

_WEIGHT_UNIT_MAP = {
    "kg": "KILOGRAMS",
    "g": "GRAMS",
    "lb": "POUNDS",
    "oz": "OUNCES",
}


def split_metafield_identifier(raw: str) -> tuple[str, str] | None:
    """"measurements.height" -> ("measurements", "height"); "color" -> ("custom", "color")."""
    namespace, dot, key = raw.rpartition(".")
    if not dot:
        return METAFIELD_NAMESPACE, raw
    if not namespace.strip() or not key.strip():
        return None
    return namespace.strip(), key.strip()


def build_normalized_product_sync_payload(
    item: Mapping[str, object],
    *,
    shop_integration_id: str | None = None,
) -> dict:
    # `article_number` is ManagerBeyo's canonical name for Shopify's barcode.
    # `item_article_number` remains a compatibility alias for older callers.
    barcode = _clean_str(item.get("article_number")) or _clean_str(
        item.get("item_article_number")
    )

    product = {
        "title": _required_str(item.get("title")),
        "descriptionHtml": _clean_str(item.get("description")),
        # Status and tags are only sent when the caller provided them, so an
        # update never resets an existing product's status or wipes its tags.
        # New products default to DRAFT in create_shopify_product.
        "status": _normalize_status(item.get("status")),
        "tags": _normalize_tags(item.get("tags")),
        "productType": _clean_str(item.get("product_category")),
    }

    inventory_item: dict[str, object] = {}
    sku = _clean_str(item.get("sku"))
    if sku is not None:
        inventory_item["sku"] = sku

    weight_payload = _normalize_weight(item.get("weight"))
    if weight_payload is not None:
        inventory_item["measurement"] = {"weight": weight_payload}

    variant = {
        "barcode": barcode,
        "price": _clean_str(item.get("price")),
        "inventoryItem": inventory_item or None,
    }

    metafields = []
    for key, value in ((item.get("metafields") or {}) or {}).items():
        cleaned_key = _clean_str(key)
        identifier = split_metafield_identifier(cleaned_key) if cleaned_key else None
        if identifier is None:
            continue
        namespace, bare_key = identifier
        metafield_type = "single_line_text_field"
        metafield_value = value
        if isinstance(value, Mapping) and ("type" in value or "value" in value):
            metafield_type = _clean_str(value.get("type")) or "single_line_text_field"
            metafield_value = value.get("value")
        metafields.append(
            {
                "namespace": namespace,
                "key": bare_key,
                "type": metafield_type,
                "value": _stringify_metafield_value(metafield_value),
            }
        )

    metafield_identifiers = {(metafield["namespace"], metafield["key"]) for metafield in metafields}
    metafields_delete = []
    for key in item.get("metafields_to_delete") or []:
        cleaned_key = _clean_str(key)
        split = split_metafield_identifier(cleaned_key) if cleaned_key else None
        if split is None or split in metafield_identifiers:
            continue
        identifier = {"namespace": split[0], "key": split[1]}
        if identifier not in metafields_delete:
            metafields_delete.append(identifier)

    payload = {
        "product": _drop_none(product),
        "variant": _drop_none(variant),
        "metafields": metafields,
    }
    if metafields_delete:
        payload["metafields_delete"] = metafields_delete
    image_id = _clean_str(item.get("image_id"))
    image_url = _clean_str(item.get("image_url"))
    if image_id is not None:
        payload["image"] = {"image_id": image_id}
    elif image_url is not None:
        payload["image"] = {"image_url": image_url}
    image_alt_text = _clean_str(item.get("image_alt_text"))
    if image_alt_text is not None:
        payload["image_alt_text"] = image_alt_text

    quantities = []
    for inventory_quantity in item.get("inventory_quantities") or []:
        if not isinstance(inventory_quantity, Mapping):
            continue
        if (
            shop_integration_id is not None
            and inventory_quantity.get("shop_integration_id") != shop_integration_id
        ):
            continue
        quantity = inventory_quantity.get("quantity")
        location_id = _clean_str(inventory_quantity.get("location_id"))
        if isinstance(quantity, int) and quantity >= 0 and location_id is not None:
            quantities.append(
                {
                    "location_id": location_id,
                    "quantity": quantity,
                }
            )
    if quantities:
        payload["inventory"] = {"quantities": quantities}
    return payload


def _normalize_status(value: object) -> str | None:
    status = _clean_str(value)
    if status is None:
        return None
    return status.upper()


def _normalize_tags(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    normalized: list[str] = []
    for tag in value:
        cleaned = _clean_str(tag)
        if cleaned is not None:
            normalized.append(cleaned)
    return normalized


def _normalize_weight(value: object) -> dict[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    unit = _WEIGHT_UNIT_MAP[str(value["unit"]).strip().lower()]
    return {
        "value": float(value["value"]),
        "unit": unit,
    }


def _drop_none(payload: Mapping[str, object]) -> dict:
    return {key: value for key, value in payload.items() if value is not None}


def _required_str(value: object) -> str:
    cleaned = _clean_str(value)
    if cleaned is None:
        raise ValueError("title is required")
    return cleaned


def _clean_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _stringify_metafield_value(value: object) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"))
