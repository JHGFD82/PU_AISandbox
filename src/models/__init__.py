"""Public API for the models package.

Re-exports every symbol from the three submodules so callers can use either
``from src.models import X`` or ``from src.models.catalog import X``.
"""

from .doc_block import ParagraphBlock, TableBlock
from .embedded_media import EmbeddedMedia
from .makers import refresh_model_makers
from .catalog import (
    MODEL_CATALOG_FILE,
    clear_rejected_fields,
    get_available_models,
    endpoint_label,
    model_company,
    model_endpoint,
    model_owner,
    models_in_reading_order,
    models_with_rejected_fields,
    cannot_read_images_message,
    cheapest_model,
    get_model_catalog_path,
    get_model_max_completion_tokens,
    get_model_max_output_tokens,
    within_output_limit,
    response_cap,
    get_model_pricing,
    get_model_system_role,
    get_monthly_limit,
    get_pricing_unit,
    get_vision_capable_models,
    is_model_access_error,
    is_sampling_param_deprecated_error,
    load_model_catalog,
    model_accepts_sampling_params,
    model_preferences,
    model_rejected_fields,
    model_supports_vision,
    model_max_tokens_field,
    record_rejected_field,
    remove_model_from_catalog,
    save_model_catalog,
    record_sampling_params_rejected,
)
from .endpoint_models import (
    endpoint_model_name,
    endpoint_of,
    endpoints_running,
    remember_endpoint_model,
    sync_endpoint_models,
)
from .output_options import OutputOptions
from .pricing import (
    PORTKEY_PRICING_API_BASE,
    add_model_to_catalog,
    maybe_sync_model_pricing,
    update_all_pricing,
)
from .resolver import resolve_model

__all__ = [
    # catalog
    "MODEL_CATALOG_FILE",
    "get_model_catalog_path",
    "load_model_catalog",
    "save_model_catalog",
    "clear_rejected_fields",
    "get_available_models",
    "endpoint_label",
    "refresh_model_makers",
    "model_company",
    "model_endpoint",
    "model_owner",
    "models_in_reading_order",
    "models_with_rejected_fields",
    "cannot_read_images_message",
    "cheapest_model",
    "get_model_pricing",
    "get_pricing_unit",
    "get_monthly_limit",
    "model_supports_vision",
    "get_vision_capable_models",
    "get_model_system_role",
    "model_max_tokens_field",
    "model_accepts_sampling_params",
    "model_preferences",
    "model_rejected_fields",
    "get_model_max_completion_tokens",
    "get_model_max_output_tokens",
    "within_output_limit",
    "response_cap",
    # catalog (continued)
    "is_model_access_error",
    "record_rejected_field",
    "remove_model_from_catalog",
    "is_sampling_param_deprecated_error",
    "record_sampling_params_rejected",
    # pricing
    "PORTKEY_PRICING_API_BASE",
    "add_model_to_catalog",
    "maybe_sync_model_pricing",
    "update_all_pricing",
    # resolver
    "resolve_model",
    # endpoint models
    "endpoint_model_name",
    "endpoint_of",
    "endpoints_running",
    "remember_endpoint_model",
    "sync_endpoint_models",
    # output options
    "OutputOptions",
    # embedded media
    "EmbeddedMedia",
    # doc blocks
    "ParagraphBlock",
    "TableBlock",
]
