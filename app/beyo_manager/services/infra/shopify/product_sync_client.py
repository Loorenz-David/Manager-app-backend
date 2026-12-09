from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from beyo_manager.domain.shopify.product_sync_payloads import (
    DEFAULT_CREATE_PRODUCT_STATUS,
    METAFIELD_NAMESPACE,
    PRODUCT_SYNC_METAFIELD_NAMESPACES,
)
from beyo_manager.errors.external_service import (
    ShopifyGraphQLNonRetryableError,
    ShopifyGraphQLRetryableError,
)
from beyo_manager.services.infra.shopify.graphql_client import (
    execute_shopify_graphql,
    quote_shopify_search_term,
    raise_for_graphql_user_errors,
)

IdentityType = str
_VARIANTS_FIRST = 10
# Shopify's metafieldsSet input limit, owned by this API adapter.
_METAFIELDS_SET_BATCH_SIZE = 25
_SNAPSHOT_METAFIELDS_FIRST = 100
_SNAPSHOT_INVENTORY_LEVELS_FIRST = 50

# Batched barcode pricing lookup: one search request covers many barcodes.
BARCODE_LOOKUP_PAGE_SIZE = 250
_BARCODE_LOOKUP_MAX_PAGES = 20
_MAX_ATTEMPTS = 5
_RETRY_BASE_SECONDS = 1.0
_RETRY_MAX_SECONDS = 30.0

FIND_PRODUCT_VARIANTS_BY_IDENTITY_QUERY = """
query FindProductVariantsByIdentity($searchQuery: String!, $first: Int!) {
  productVariants(first: $first, query: $searchQuery) {
    edges {
      node {
        id
        sku
        barcode
        product {
          id
          status
        }
        inventoryItem {
          id
        }
      }
    }
  }
}
"""

FIND_PRODUCT_VARIANT_PRICING_BY_BARCODE_QUERY = """
query FindProductVariantPricingByBarcode($searchQuery: String!, $first: Int!, $after: String) {
  productVariants(first: $first, query: $searchQuery, after: $after) {
    edges {
      node {
        id
        sku
        barcode
        price
        product {
          id
          title
          status
        }
      }
    }
    pageInfo {
      hasNextPage
      endCursor
    }
  }
}
"""

CREATE_PRODUCT_MUTATION = """
mutation CreateProduct($product: ProductCreateInput!) {
  productCreate(product: $product) {
    product {
      id
      status
      variants(first: 1) {
        edges {
          node {
            id
          }
        }
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

UPDATE_PRODUCT_MUTATION = """
mutation UpdateProduct($product: ProductUpdateInput!) {
  productUpdate(product: $product) {
    product {
      id
      status
    }
    userErrors {
      field
      message
    }
  }
}
"""

CREATE_PRODUCT_WITH_MEDIA_MUTATION = """
mutation CreateProduct($product: ProductCreateInput!, $media: [CreateMediaInput!]) {
  productCreate(product: $product, media: $media) {
    product {
      id
      status
      media(first: 1) {
        nodes {
          id
          status
        }
      }
      variants(first: 1) {
        edges {
          node {
            id
          }
        }
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

UPDATE_PRODUCT_WITH_MEDIA_MUTATION = """
mutation UpdateProduct($product: ProductUpdateInput!, $media: [CreateMediaInput!]) {
  productUpdate(product: $product, media: $media) {
    product {
      id
      status
      media(first: 1) {
        nodes {
          id
          status
        }
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

BULK_UPDATE_VARIANT_MUTATION = """
mutation BulkUpdateVariant($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) {
    productVariants {
      id
      barcode
      inventoryItem {
        id
        sku
      }
    }
    userErrors {
      field
      message
    }
  }
}
"""

SET_METAFIELDS_MUTATION = """
mutation SetMetafields($metafields: [MetafieldsSetInput!]!) {
  metafieldsSet(metafields: $metafields) {
    metafields {
      id
      key
      namespace
    }
    userErrors {
      field
      message
    }
  }
}
"""

GET_PRODUCT_CORE_QUERY = """
query GetProductCore($id: ID!) {
  product(id: $id) {
    id
    variants(first: 1) {
      nodes {
        id
        inventoryItem {
          id
        }
      }
    }
  }
}
"""

GET_PRODUCT_SNAPSHOT_QUERY = """
query GetProductSnapshot($id: ID!, $metafieldsFirst: Int!, $levelsFirst: Int!) {
  product(id: $id) {
    id
    title
    descriptionHtml
    status
    variants(first: 1) {
      nodes {
        id
        sku
        barcode
        inventoryItem {
          id
          inventoryLevels(first: $levelsFirst) {
            nodes {
              location {
                id
                isActive
                isFulfillmentService
              }
              quantities(names: ["available"]) {
                name
                quantity
              }
            }
          }
        }
      }
    }
__SNAPSHOT_METAFIELD_SELECTIONS__
  }
}
"""

# One aliased metafields(...) selection per namespace the form reads back.
GET_PRODUCT_SNAPSHOT_QUERY = GET_PRODUCT_SNAPSHOT_QUERY.replace(
    "__SNAPSHOT_METAFIELD_SELECTIONS__",
    "\n".join(
        f"""    metafields_{namespace}: metafields(first: $metafieldsFirst, namespace: "{namespace}") {{
      nodes {{
        namespace
        key
        type
        value
        definition {{
          id
        }}
      }}
    }}"""
        for namespace in PRODUCT_SYNC_METAFIELD_NAMESPACES
    ),
)

DELETE_METAFIELDS_MUTATION = """
mutation DeleteMetafields($metafields: [MetafieldIdentifierInput!]!) {
  metafieldsDelete(metafields: $metafields) {
    deletedMetafields {
      key
      namespace
      ownerId
    }
    userErrors {
      field
      message
    }
  }
}
"""


async def find_product_variant_by_identity(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    sku: str | None,
    barcode: str | None,
) -> list[dict]:
    """Search by sku, falling back to barcode only if sku finds no exact match.

    Product synchronization passes only barcode because article number is its
    sole catalog identity. The dual-identity fallback remains available as a
    lower-level Shopify query capability for callers with a different policy.
    """
    if sku is not None:
        sku_nodes = await _search_product_variants_by_identity(
            shop_domain=shop_domain,
            access_token_encrypted=access_token_encrypted,
            identity_type="sku",
            identity_value=sku,
        )
        if _has_exact_variant_match(sku_nodes, identity_key="sku", identity_value=sku) or barcode is None:
            return sku_nodes

    if barcode is None:
        return []

    return await _search_product_variants_by_identity(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        identity_type="barcode",
        identity_value=barcode,
    )


def group_variants_by_barcode(
    variant_nodes: Sequence[dict],
    barcodes: Sequence[str],
) -> dict[str, list[dict]]:
    """Bucket variant nodes under the requested barcode they exactly match.

    Shopify's search is fuzzy, so a batched lookup returns nodes for barcodes
    nobody asked about and near-misses of the ones we did. Every requested
    barcode gets a key: an empty list means "no exact match", which is what
    keeps a batched lookup indistinguishable from N single lookups.
    """
    buckets: dict[str, list[dict]] = {}
    for barcode in barcodes:
        cleaned = _clean_str(barcode)
        if cleaned is not None:
            buckets.setdefault(cleaned, [])
    for node in variant_nodes:
        cleaned = _clean_str((node or {}).get("barcode"))
        if cleaned is not None and cleaned in buckets:
            buckets[cleaned].append(node)
    return buckets


async def find_product_variant_pricing_by_barcodes(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    barcodes: Sequence[str],
) -> dict[str, list[dict]]:
    """Look up listing prices for many barcodes in one search request.

    Returns a bucket per requested barcode. Paginates until the connection is
    exhausted so a barcode can never be reported missing merely because its
    match fell beyond the first page, and retries throttled/transient failures
    with exponential backoff.
    """
    unique_barcodes = list(
        dict.fromkeys(
            cleaned for cleaned in (_clean_str(barcode) for barcode in barcodes) if cleaned is not None
        )
    )
    if not unique_barcodes:
        return {}

    search_query = " OR ".join(
        f"barcode:{quote_shopify_search_term(barcode)}" for barcode in unique_barcodes
    )
    nodes: list[dict] = []
    after: str | None = None
    for page in range(1, _BARCODE_LOOKUP_MAX_PAGES + 1):
        variables = {
            "searchQuery": search_query,
            "first": BARCODE_LOOKUP_PAGE_SIZE,
            "after": after,
        }
        data = await _call_with_retry(
            lambda variables=variables: execute_shopify_graphql(
                shop_domain=shop_domain,
                access_token_encrypted=access_token_encrypted,
                query=FIND_PRODUCT_VARIANT_PRICING_BY_BARCODE_QUERY,
                variables=variables,
                operation_name="find_product_variant_pricing_by_barcodes",
            ),
            operation_name="find_product_variant_pricing_by_barcodes",
        )
        connection = data.get("productVariants") or {}
        edges = connection.get("edges") or []
        nodes.extend(((edge or {}).get("node") or {}) for edge in edges)
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = _clean_str(page_info.get("endCursor"))
        if after is None:
            break
        if page == _BARCODE_LOOKUP_MAX_PAGES:
            # Truncating here would report exact matches as missing, so fail
            # loudly and let the caller fall back to per-barcode lookups.
            raise ShopifyGraphQLNonRetryableError(
                "Shopify barcode lookup exceeded the page budget.",
                error_code="barcode_lookup_page_budget_exceeded",
            )

    return group_variants_by_barcode(nodes, unique_barcodes)


async def find_product_variant_pricing_by_barcode(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    barcode: str,
) -> list[dict]:
    """Return variants whose barcode matches exactly, with their listing price."""
    buckets = await find_product_variant_pricing_by_barcodes(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        barcodes=[barcode],
    )
    cleaned = _clean_str(barcode)
    return buckets.get(cleaned, []) if cleaned is not None else []


async def _call_with_retry(
    operation: Callable[[], Awaitable[Any]],
    *,
    operation_name: str,
) -> Any:
    del operation_name  # kept in the helper contract for call-site observability/debugging
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return await operation()
        except ShopifyGraphQLRetryableError:
            if attempt == _MAX_ATTEMPTS:
                raise
            await asyncio.sleep(min(_RETRY_BASE_SECONDS * (2 ** (attempt - 1)), _RETRY_MAX_SECONDS))


async def create_shopify_product(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    normalized_payload: dict,
    media: list[dict] | None = None,
) -> dict:
    variables = {
        "product": {
            "status": DEFAULT_CREATE_PRODUCT_STATUS,
            **normalized_payload["product"],
        },
    }
    query = CREATE_PRODUCT_MUTATION
    if media:
        variables["media"] = media
        query = CREATE_PRODUCT_WITH_MEDIA_MUTATION
    data = await execute_shopify_graphql(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        query=query,
        variables=variables,
        operation_name="create_shopify_product",
    )
    response = data.get("productCreate") or {}
    raise_for_graphql_user_errors(
        user_errors=response.get("userErrors"),
        operation_name="create_shopify_product",
        shop_domain=shop_domain,
    )
    product = response.get("product") or {}
    product_id = _required_id(product.get("id"), "Shopify product id missing after create.")
    default_variant_edges = ((product.get("variants") or {}).get("edges") or [])
    default_variant = ((default_variant_edges[0] or {}).get("node") or {}) if default_variant_edges else {}
    variant_id = _required_id(default_variant.get("id"), "Shopify default variant id missing after create.")

    result = {
        "shopify_product_id": product_id,
        "shopify_variant_id": variant_id,
    }
    result.update(_media_result(product))
    return result


async def update_shopify_product(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    shopify_product_id: str,
    shopify_variant_id: str,
    normalized_payload: dict,
    fallback_inventory_item_id: str | None = None,
    media: list[dict] | None = None,
) -> dict:
    variables = {
        "product": {
            "id": shopify_product_id,
            **normalized_payload["product"],
        }
    }
    query = UPDATE_PRODUCT_MUTATION
    if media:
        variables["media"] = media
        query = UPDATE_PRODUCT_WITH_MEDIA_MUTATION
    data = await execute_shopify_graphql(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        query=query,
        variables=variables,
        operation_name="update_shopify_product",
    )
    response = data.get("productUpdate") or {}
    raise_for_graphql_user_errors(
        user_errors=response.get("userErrors"),
        operation_name="update_shopify_product",
        shop_domain=shop_domain,
    )

    result = {
        "shopify_product_id": shopify_product_id,
        "shopify_variant_id": shopify_variant_id,
    }
    if fallback_inventory_item_id is not None:
        result["shopify_inventory_item_id"] = fallback_inventory_item_id
    result.update(_media_result(response.get("product") or {}))
    return result


async def configure_shopify_product_variant(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    shopify_product_id: str,
    shopify_variant_id: str,
    normalized_payload: dict,
    operation_name: str,
) -> dict:
    updated_variant_id, inventory_item_id = await _bulk_update_variant(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        product_id=shopify_product_id,
        variant_payload={"id": shopify_variant_id, **normalized_payload["variant"]},
        operation_name=operation_name,
    )
    result = {"shopify_variant_id": updated_variant_id}
    if inventory_item_id is not None:
        result["shopify_inventory_item_id"] = inventory_item_id
    return result


async def set_shopify_product_metafields(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    shopify_product_id: str,
    metafields: list[dict],
) -> None:
    """Set all metafields in ordered batches, stopping at the first failure.

    Each batch is atomic in Shopify; earlier batches can persist if a later one
    fails. Replaying the same set values is safe under the existing sync retry.
    """
    for start in range(0, len(metafields), _METAFIELDS_SET_BATCH_SIZE):
        batch = metafields[start : start + _METAFIELDS_SET_BATCH_SIZE]
        data = await execute_shopify_graphql(
            shop_domain=shop_domain,
            access_token_encrypted=access_token_encrypted,
            query=SET_METAFIELDS_MUTATION,
            variables={
                "metafields": [
                    {
                        "ownerId": shopify_product_id,
                        "namespace": metafield.get("namespace") or METAFIELD_NAMESPACE,
                        "key": metafield["key"],
                        "type": metafield["type"],
                        "value": metafield["value"],
                    }
                    for metafield in batch
                ]
            },
            operation_name="set_shopify_product_metafields",
        )
        response = data.get("metafieldsSet") or {}
        raise_for_graphql_user_errors(
            user_errors=response.get("userErrors"),
            operation_name="set_shopify_product_metafields",
            shop_domain=shop_domain,
        )


async def get_shopify_product_core(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    shopify_product_id: str,
) -> dict | None:
    """Return the product's id, first variant id and inventory item id.

    Returns None when the product no longer exists in Shopify (deleted by a
    merchant), so callers can fall back to identity lookup or creation.
    """
    data = await execute_shopify_graphql(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        query=GET_PRODUCT_CORE_QUERY,
        variables={"id": shopify_product_id},
        operation_name="get_shopify_product_core",
    )
    product = data.get("product")
    if not product:
        return None
    product_id = _clean_str(product.get("id"))
    variant_nodes = (product.get("variants") or {}).get("nodes") or []
    variant = (variant_nodes[0] or {}) if variant_nodes else {}
    variant_id = _clean_str(variant.get("id"))
    if product_id is None or variant_id is None:
        return None
    return {
        "shopify_product_id": product_id,
        "shopify_variant_id": variant_id,
        "shopify_inventory_item_id": _clean_str((variant.get("inventoryItem") or {}).get("id")),
    }


async def get_shopify_product_snapshot(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    shopify_product_id: str,
) -> dict | None:
    """Read the fields the product sync form edits, live from Shopify.

    Returns None when the product no longer exists.
    """
    data = await execute_shopify_graphql(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        query=GET_PRODUCT_SNAPSHOT_QUERY,
        variables={
            "id": shopify_product_id,
            "metafieldsFirst": _SNAPSHOT_METAFIELDS_FIRST,
            "levelsFirst": _SNAPSHOT_INVENTORY_LEVELS_FIRST,
        },
        operation_name="get_shopify_product_snapshot",
    )
    product = data.get("product")
    if not product:
        return None
    variant_nodes = (product.get("variants") or {}).get("nodes") or []
    variant = (variant_nodes[0] or {}) if variant_nodes else {}
    inventory_item = variant.get("inventoryItem") or {}
    inventory: list[dict] = []
    for level in (inventory_item.get("inventoryLevels") or {}).get("nodes") or []:
        location = (level or {}).get("location") or {}
        location_id = _clean_str(location.get("id"))
        # Only locations the inventory writer accepts (_sync_absolute_inventory),
        # so resubmitting the prefilled form cannot fail on an unusable location.
        if (
            location_id is None
            or location.get("isActive") is False
            or location.get("isFulfillmentService") is True
        ):
            continue
        available = next(
            (
                quantity.get("quantity")
                for quantity in (level.get("quantities") or [])
                if (quantity or {}).get("name") == "available"
            ),
            None,
        )
        if isinstance(available, int):
            inventory.append({"location_id": location_id, "quantity": available})
    metafield_nodes = [
        node
        for namespace in PRODUCT_SYNC_METAFIELD_NAMESPACES
        for node in (product.get(f"metafields_{namespace}") or {}).get("nodes") or []
    ]
    metafields = [
        {
            "namespace": _clean_str((node or {}).get("namespace")) or METAFIELD_NAMESPACE,
            "key": node.get("key"),
            "type": node.get("type"),
            "value": node.get("value"),
            # The form identifies a metafield field by its definition id.
            "definition_id": _clean_str((node.get("definition") or {}).get("id")),
        }
        for node in metafield_nodes
        if _clean_str((node or {}).get("key")) is not None
    ]
    return {
        "shopify_product_id": _clean_str(product.get("id")) or shopify_product_id,
        "title": product.get("title"),
        "description_html": product.get("descriptionHtml"),
        "status": product.get("status"),
        "sku": _clean_str(variant.get("sku")),
        "barcode": _clean_str(variant.get("barcode")),
        "metafields": metafields,
        "inventory": inventory,
    }


async def delete_shopify_product_metafields(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    shopify_product_id: str,
    identifiers: list[dict],
) -> None:
    """Delete product metafields by namespace/key in ordered batches.

    Deleting a metafield that does not exist is a no-op in Shopify, so replays
    under the sync retry are safe.
    """
    for start in range(0, len(identifiers), _METAFIELDS_SET_BATCH_SIZE):
        batch = identifiers[start : start + _METAFIELDS_SET_BATCH_SIZE]
        data = await execute_shopify_graphql(
            shop_domain=shop_domain,
            access_token_encrypted=access_token_encrypted,
            query=DELETE_METAFIELDS_MUTATION,
            variables={
                "metafields": [
                    {
                        "ownerId": shopify_product_id,
                        "namespace": identifier["namespace"],
                        "key": identifier["key"],
                    }
                    for identifier in batch
                ]
            },
            operation_name="delete_shopify_product_metafields",
        )
        response = data.get("metafieldsDelete") or {}
        raise_for_graphql_user_errors(
            user_errors=response.get("userErrors"),
            operation_name="delete_shopify_product_metafields",
            shop_domain=shop_domain,
        )


async def _search_product_variants_by_identity(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    identity_type: IdentityType,
    identity_value: str,
) -> list[dict]:
    data = await execute_shopify_graphql(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        query=FIND_PRODUCT_VARIANTS_BY_IDENTITY_QUERY,
        variables={
            "searchQuery": f"{identity_type}:{quote_shopify_search_term(identity_value)}",
            "first": _VARIANTS_FIRST,
        },
        operation_name=f"find_product_variants_by_{identity_type}",
    )
    edges = (data.get("productVariants") or {}).get("edges") or []
    return [((edge or {}).get("node") or {}) for edge in edges]


async def _bulk_update_variant(
    *,
    shop_domain: str,
    access_token_encrypted: str,
    product_id: str,
    variant_payload: dict,
    operation_name: str,
) -> tuple[str, str | None]:
    data = await execute_shopify_graphql(
        shop_domain=shop_domain,
        access_token_encrypted=access_token_encrypted,
        query=BULK_UPDATE_VARIANT_MUTATION,
        variables={
            "productId": product_id,
            "variants": [variant_payload],
        },
        operation_name=operation_name,
    )
    response = data.get("productVariantsBulkUpdate") or {}
    raise_for_graphql_user_errors(
        user_errors=response.get("userErrors"),
        operation_name=operation_name,
        shop_domain=shop_domain,
    )
    variants = response.get("productVariants") or []
    variant = (variants[0] or {}) if variants else {}
    updated_variant_id = _clean_str(variant.get("id"))
    inventory_item = variant.get("inventoryItem") or {}
    return (
        updated_variant_id or str(variant_payload["id"]),
        _clean_str(inventory_item.get("id")),
    )


def _has_exact_variant_match(variant_nodes: list[dict], *, identity_key: str, identity_value: str) -> bool:
    expected = _clean_str(identity_value)
    if expected is None:
        return False
    return any(_clean_str(variant.get(identity_key)) == expected for variant in variant_nodes)


def _clean_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _required_id(value: object, message: str) -> str:
    cleaned = _clean_str(value)
    if cleaned is None:
        raise ValueError(message)
    return cleaned


def _media_result(product: dict) -> dict:
    nodes = ((product.get("media") or {}).get("nodes") or [])
    media = (nodes[0] or {}) if nodes else {}
    media_id = _clean_str(media.get("id"))
    if media_id is None:
        return {}
    return {
        "shopify_media_id": media_id,
        "media_status": _clean_str(media.get("status")),
    }
