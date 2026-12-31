"""Portable LiteLLM configurations containing environment references, never keys."""
from __future__ import annotations

import hashlib
import json
import math
import re
import uuid

CONFIG_URL = "https://www.f24-sales.com/litellm-config.json"
CATALOG_URL = "https://www.f24-sales.com/litellm-free.yaml"
OWNER = "f24-sales-import"
PROVIDERS = {
    "amdcn": ("https://developer.amd.com.cn/radeon/api/v1", "AMDCN_API_KEY"),
    "amdtokenlab": ("https://api.tokenlab.amd.com/v1", "AMDTOKENLAB_API_KEY"),
    "bazaarlink": ("https://api.bazaarlink.ai/v1", "BAZAARLINK_API_KEY"),
    "kado": ("https://api.kado.so/v1", "KADO_API_KEY"),
    "vaaya": ("https://vaaya.ai/api/llm/v1", "VAAYA_API_KEY"),
    "dlnew": ("https://api.dl.new/v1", "DLNEW_API_KEY"),
    "edgeone": ("https://ai-gateway.edgeone.link/v1", "EDGEONE_API_KEY"),
    "cloudflare": ("os.environ/CLOUDFLARE_AI_BASE_URL", "CLOUDFLARE_AI_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "kilo": ("https://api.kilo.ai/api/gateway", "KILO_API_KEY"),
    "nous": ("https://inference-api.nousresearch.com/v1", "NOUS_API_KEY"),
    "opencode": ("https://opencode.ai/zen/v1", "OPENCODE_API_KEY"),
    "nvidia": ("https://integrate.api.nvidia.com/v1", "NVIDIA_API_KEY"),
    "infron": ("https://api.infron.ai/v1", "INFRON_API_KEY"),
    "gmi": ("https://api.gmi-serving.com/v1", "GMI_API_KEY"),
    "experiential": ("https://api.experientiallabs.ai/v1", "EXPLABS_API_KEY"),
    "tokenharbor": ("https://tokenharbor.ai/v1", "TOKENHARBOR_API_KEY"),
    "river": ("https://api.river.ai/v1", "RIVER_API_KEY"),
    "localmaxxing": ("https://www.localmaxxing.com/api/rentals", "LOCALMAXXING_API_KEY"),
    "kenari": ("https://kenari.id/v1", "KENARI_API_KEY"),
    "zai": ("https://api.z.ai/api/paas/v4", "ZAI_API_KEY"),
    "intern": ("https://discovery-api.intern-ai.org.cn/v1", "INTERN_API_KEY"),
    "google": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
}
GROQ_EFFORTS = {
    "openai/gpt-oss-20b": ("high", "low"), "openai/gpt-oss-120b": ("high", "low"),
    "qwen/qwen3-32b": ("default", "none"), "qwen/qwen3.8-27b": ("high", "none"),
}


def model_id(provider, upstream, variant):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{CONFIG_URL}#{provider}/{upstream}/{variant}"))


def route_params(provider, upstream, variant):
    base, key = PROVIDERS[provider]
    params = {"model": "openai/" + upstream, "api_base": base, "api_key": "os.environ/" + key}
    if provider == "localmaxxing":
        rental, sep, model = upstream.partition("/")
        if variant != "base" or not re.fullmatch(r"[a-z0-9]+", rental) or not sep or not model:
            raise ValueError("Invalid LocalMaxxing rental route")
        return {**params, "model": "openai/" + model, "api_base": f"{base}/{rental}/v1"}
    if provider == "openrouter" and variant in {"think", "fast"}:
        params["extra_body"] = {"reasoning": {"enabled": variant == "think"}}
    elif provider == "groq" and variant in {"think", "fast"} and upstream in GROQ_EFFORTS:
        params["reasoning_effort"] = GROQ_EFFORTS[upstream][0 if variant == "think" else 1]
    elif variant != "base":
        raise ValueError("Unsupported route preset in export")
    if provider == "kado" and upstream == "kado":
        params["extra_body"] = {"safety_identifier": "scan"}
    if provider == "nous":
        params["extra_body"] = {"tags": ["user=free-sync"]}
    if provider == "infron" and upstream == "sao10k/l3.1-70b-hanami-x1":
        # Infron lists this route as text-only without function calling. Open
        # WebUI may still send optional tool fields; LiteLLM must drop them
        # explicitly because the generic OpenAI adapter otherwise considers
        # tool_choice supported and forwards it upstream.
        params["drop_params"] = True
        params["additional_drop_params"] = [
            "tools", "tool_choice", "functions", "function_call", "parallel_tool_calls",
        ]
    return params




def validate_metadata(value, max_bytes=131072, max_items=10000):
    """Keep descriptive model information bounded, inert JSON data."""
    if not isinstance(value, dict):
        raise ValueError("Invalid descriptive model metadata")
    count = 0

    def visit(item, depth=0):
        nonlocal count
        count += 1
        if depth > 12 or count > max_items:
            raise ValueError("Model metadata exceeds the nesting or item limit")
        if item is None or isinstance(item, (bool, int)):
            return
        if isinstance(item, float) and math.isfinite(item):
            return
        if isinstance(item, str) and len(item) <= 32768:
            return
        if isinstance(item, list):
            for child in item:
                visit(child, depth + 1)
            return
        if isinstance(item, dict) and all(isinstance(key, str) and len(key) <= 256 for key in item):
            for child in item.values():
                visit(child, depth + 1)
            return
        raise ValueError("Model metadata must contain bounded JSON values")

    visit(value)
    if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()) > max_bytes:
        raise ValueError("Model metadata exceeds the size limit")


def validate_config(document):
    """Downloaded config cannot redirect a locally supplied key to another host."""
    if not isinstance(document, dict):
        raise ValueError("Expected a LiteLLM model_list document")
    if set(document) != {"model_list"}:
        expected = {"schema_version", "catalog_updated_at", "checked_at", "models", "aggregators", "model_list"}
        if (set(document) not in (expected, expected | {"research"})
                or type(document.get("schema_version")) is not int or document.get("schema_version") != 1
                or not isinstance(document.get("catalog_updated_at"), str)
                or not isinstance(document.get("checked_at"), str)
                or not isinstance(document.get("models"), list)
                or not isinstance(document.get("aggregators"), dict)):
            raise ValueError("Expected a supported published catalog or LiteLLM model_list document")
        if "research" in document:
            validate_metadata(document["research"], max_bytes=5_000_000, max_items=100000)
    rows = document["model_list"]
    if not isinstance(rows, list) or not rows or len(rows) > 5000:
        raise ValueError("Invalid or empty model_list")
    ids, names = set(), set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"model_name", "litellm_params", "model_info"}:
            raise ValueError("Unexpected fields in model entry")
        info = row["model_info"]
        if not isinstance(info, dict):
            raise ValueError("Invalid model_info")
        provider, upstream, variant = info.get("f24_provider"), info.get("f24_upstream_id"), info.get("f24_variant")
        if (not isinstance(provider, str) or provider not in PROVIDERS or not isinstance(upstream, str) or not upstream
                or any(ord(c) < 32 for c in upstream) or not isinstance(variant, str) or variant not in {"base", "think", "fast"}):
            raise ValueError("Unknown provider, upstream model or preset")
        expected_name = provider + "/" + upstream + ("-" + variant if variant != "base" else "")
        expected_params = route_params(provider, upstream, variant)
        capability_fields = set()
        if provider == "llm7" and "supports_function_calling" in info:
            from llm7_policy import TOOL_FIELDS
            capability_fields = {"supports_vision", "supports_function_calling"}
            if any(type(info.get(key)) is not bool for key in capability_fields):
                raise ValueError("Invalid LLM7 capability flags")
            if not info["supports_function_calling"]:
                expected_params["additional_drop_params"] = list(TOOL_FIELDS)
        # Older snapshots predate the Kado identifier. Accept only the exact old shape.
        if (expected_name == "kado/kado" and isinstance(row["litellm_params"], dict)
                and "extra_body" not in row["litellm_params"]):
            expected_params.pop("extra_body", None)
        if row["model_name"] != expected_name or row["litellm_params"] != expected_params:
            raise ValueError("Model name, API endpoint, key reference or preset differs from the supported export")
        required_info = {"id", "managed_by", "f24_provider", "f24_upstream_id", "f24_variant", "source", "checked_at", "access_groups"}
        required_info.update(capability_fields)
        if (info.get("managed_by") != OWNER or info.get("source") != CONFIG_URL
                or info.get("id") != model_id(provider, upstream, variant)
                or info.get("access_groups") != ["litellm-free"]
                or set(info) not in (required_info, required_info | {"f24_metadata"})
                or not isinstance(info.get("checked_at"), str)):
            raise ValueError("Invalid import ownership metadata")
        if "f24_metadata" in info:
            validate_metadata(info["f24_metadata"])
        if info["id"] in ids or row["model_name"] in names:
            raise ValueError("Duplicate model in import")
        ids.add(info["id"])
        names.add(row["model_name"])
    return rows


FAMILY_ALIASES = {"nemotron", "gemini", "solar", "deepseek", "glm", "qwen"}
ROUTING_ALIASES = {"fast", "performance", "thinking"} | FAMILY_ALIASES


def split_routing_config(document):
    """Validate the portable download and separate gateway-managed alias deployments."""
    if not isinstance(document, dict) or set(document) != {"model_list", "router_settings"}:
        validate_config(document)
        return document, []
    rows = document["model_list"]
    if not isinstance(rows, list) or len(rows) > 5000 or any(not isinstance(row, dict) for row in rows):
        raise ValueError("Invalid routing download")
    routing = set(ROUTING_ALIASES)
    families = set(FAMILY_ALIASES)
    for row in rows:
        info = row.get("model_info")
        if isinstance(info, dict) and "source_route" in info:
            name = row.get("model_name")
            if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
                raise ValueError("Invalid routing alias")
            routing.add(name)
            if "route_effort" in info:
                families.add(name)
    base = {"model_list": [r for r in rows if r.get("model_name") not in routing]}
    sources = {r["model_name"]: r for r in validate_config(base)}
    aliases = [r for r in rows if r.get("model_name") in routing]
    seen = {r["model_info"]["id"] for r in sources.values()}
    for row in aliases:
        info, params = row["model_info"], row["litellm_params"]
        source = sources.get(info["source_route"])
        if source is None or set(row) != {"model_name", "litellm_params", "model_info"}:
            raise ValueError("Unknown source route for alias deployment")
        origin = source["litellm_params"]
        provider = source["model_info"]["f24_provider"]
        allowed_models = {origin["model"], provider + "/" + origin["model"].removeprefix("openai/")}
        if (info["id"] in seen or info["f24_provider"] != provider or params["model"] not in allowed_models
                or params["api_base"] != origin["api_base"] or params["api_key"] != origin["api_key"]):
            raise ValueError("Alias deployment must use its catalog source and key reference")
        expected_id = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                     f"https://www.f24-sales.com/benchmark-aliases/{row['model_name']}/{info['source_route']}"))
        valid_ids = {expected_id}
        if row["model_name"] in families:
            alias = row["model_name"]
            field = "nemotron_effort" if alias == "nemotron" else "route_effort"
            identity = f"https://www.f24-sales.com/benchmark-aliases/{row['model_name']}/{info['source_route']}/{info.get(field)}"
            valid_ids.add(str(uuid.uuid5(uuid.NAMESPACE_URL, identity)))
        if info["id"] not in valid_ids:
            raise ValueError("Invalid alias deployment ID")
        seen.add(info["id"])
        if row["model_name"] in families:
            expected = dict(origin)
            effort = info.get(field)
            route = info["source_route"]
            if effort not in ("none", "low", "medium", "high"):
                raise ValueError("Invalid family selector")
            if "order" in params:
                if type(params["order"]) is not int or params["order"] < 1:
                    raise ValueError("Invalid deployment order")
                expected["order"] = params["order"]
            if alias == "gemini":
                matches = route.startswith("google/")
                expected["additional_drop_params"] = ["store", "messages[*].reasoning_details"]
            else:
                model = route.lower().split("/")[-1]
                matches = (model.startswith(alias + "-")
                           or (alias == "qwen" and model.startswith("qwen") and model[4:5].isdigit())
                           or (alias == "deepseek" and route == "kado/kado"))
            if alias == "nemotron":
                if effort != "medium":
                    # Older low presets disabled thinking, as the new none tier does.
                    mode = {"enabled": False} if effort == "none" else {"effort": "medium" if effort == "high" else "low"}
                    if effort == "low" and params.get("extra_body", {}).get("reasoning") == {"enabled": False}:
                        mode = {"enabled": False}
                    expected["extra_body"] = {**origin.get("extra_body", {}), "reasoning": mode}
            elif "reasoning_effort" in params:
                mode = params["reasoning_effort"]
                if mode != effort and (alias, effort, mode) not in (("gemini", "none", "minimal"), ("glm", "medium", "low")):
                    raise ValueError("Invalid upstream effort")
                expected["reasoning_effort"] = mode
            if (not matches or params != expected
                    or set(info) != {"id", "source_route", "f24_provider", "checked_at", "stale", "allowed_fails_policy", field}
                    or info["checked_at"] != source["model_info"]["checked_at"] or type(info["stale"]) is not bool
                    or info["allowed_fails_policy"] not in (
                        {"NotFoundErrorAllowedFails": 0, "RateLimitErrorAllowedFails": 0},
                        {"NotFoundErrorAllowedFails": 0, "RateLimitErrorAllowedFails": 0,
                         "ServiceUnavailableErrorAllowedFails": 0})):
                raise ValueError("Invalid family source or settings")
            continue
        extra = {"rpm", "weight", "reasoning_effort", "extra_body", "additional_drop_params", "drop_params"}
        # Only the output limit may change. Keep the scanned reasoning and tag presets intact.
        presets = dict(params.get("extra_body", {}))
        budget = presets.pop("max_tokens", None)
        if (set(params) - set(origin) - extra or presets != origin.get("extra_body", {})
                or any(params.get(k) != v for k, v in origin.items() if k not in extra | {"model"})
                or set(info) - {"id", "source_route", "f24_provider", "pool_tokens", "checked_at", "stale",
                                "max_input_tokens", "allowed_fails_policy"}):
            raise ValueError("Unsupported alias deployment parameters")
        cooldown = info.get("allowed_fails_policy", {})
        if (type(params.get("drop_params", True)) is not bool
                or params["reasoning_effort"] not in ("low", "medium", "high")
                or not all(type(params[k]) is int and params[k] > 0 for k in ("rpm", "weight"))
                or ("max_tokens" in params.get("extra_body", {}) and (type(budget) is not int or budget <= 0))
                or not isinstance(params.get("additional_drop_params", []), list)
                or not all(isinstance(k, str) and all(part.removesuffix("[*]").isidentifier() for part in k.split("."))
                           for k in params.get("additional_drop_params", []))
                or type(info["pool_tokens"]) is not int or type(info["stale"]) is not bool
                or info["checked_at"] != source["model_info"]["checked_at"]
                or type(info.get("max_input_tokens", 1)) is not int
                or not isinstance(cooldown, dict)
                or set(cooldown) - {"NotFoundErrorAllowedFails", "RateLimitErrorAllowedFails", "ServiceUnavailableErrorAllowedFails"}
                or any(type(value) is not int or value != 0 for value in cooldown.values())):
            raise ValueError("Invalid alias limits or source metadata")
    router = document["router_settings"]
    allowed = {"routing_strategy", "num_retries", "cooldown_time", "fallbacks", "model_group_retry_policy",
               "enable_pre_call_checks"}
    if (not isinstance(router, dict) or set(router) - allowed or router.get("routing_strategy") != "simple-shuffle"
            or any(not isinstance(rule, dict) or set(rule) - routing
                   or any(not isinstance(chain, list) or set(chain) - routing for chain in rule.values())
                   for rule in router.get("fallbacks", []))):
        raise ValueError("Unsupported public router settings")
    policies = router.get("model_group_retry_policy", {})
    if (type(router.get("enable_pre_call_checks", True)) is not bool
            or any(type(router.get(k, 0)) is not int or router.get(k, 0) < 0 for k in ("num_retries", "cooldown_time"))
            or not isinstance(policies, dict) or set(policies) - routing
            or any(not isinstance(policy, dict) or not policy
                   or set(policy) - {"NotFoundErrorRetries", "RateLimitErrorRetries", "ServiceUnavailableErrorRetries"}
                   or any(type(value) is not int or value < 0 for value in policy.values())
                   for policy in policies.values())):
        raise ValueError("Invalid public retry policy")
    return base, aliases


def model_config_fingerprint(config):
    """Hash meaningful model configuration, using the original environment references."""
    volatile = {"checked_at", "created_at", "updated_at", "researched_at",
                "identity_reviewed_at", "open_weights_checked_at"}

    def stable(value):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items()
                    if key not in volatile and not key.startswith("probe_")}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value

    # Validation also ensures that secret bearers have not replaced key references.
    rows = sorted(validate_config(config), key=lambda row: row["model_name"])
    encoded = json.dumps(stable(rows), sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def env_template():
    lines = ["# https://www.f24-sales.com/ — LiteLLM import", "# Copy to .env; never commit real keys.",
             "# Configure only the providers you use. The importer skips blank keys."]
    lines.extend(key + "=" for _, key in PROVIDERS.values())
    if "CLOUDFLARE_AI_API_KEY=" in lines:
        lines.extend(["CLOUDFLARE_AI_ACCOUNT_ID=",
                      "# Standalone YAML uses https://api.cloudflare.com/client/v4/accounts/<account_id>/ai/v1",
                      "CLOUDFLARE_AI_BASE_URL="])
    lines.extend(["", "# Optional: API import into the LiteLLM database. Set the proxy URL in config.conf.",
                  "# Master key or an admin virtual bearer with model-management scopes.",
                  "LITELLM_ADMIN_KEY=", "# Optional fallback when LITELLM_ADMIN_KEY is blank; ordinary chat keys cannot manage models.",
                  "LITELLM_VIRTUAL_KEY=", "", "# Direct SQL import outside a LiteLLM container only:",
                  "# Use the EXISTING database URL and encryption key of your proxy.",
                  "DATABASE_URL=", "LITELLM_SALT_KEY=", "LITELLM_MASTER_KEY=", "",
                  "# Optional OpenClaw webhook for independent scan/import events. Keep both values local.",
                  "IMPORT_HOOK_URL=", "IMPORT_HOOK_BEARER=", "IMPORT_HOOK_TIMEOUT_SECONDS=30", "IMPORT_HOOK_CA_FILE=",
                  "# Send import_succeeded even when the model diff is empty.",
                  "IMPORT_HOOK_ON_NO_CHANGE=false", ""])
    return "\n".join(lines)


def config_template():
    """Portable nonsecret defaults; the generated config example uses these bytes."""
    return "\n".join([
        "# Non-secret settings. Copy to config.conf; .env holds credentials.",
        "#default-preset: " + CATALOG_URL,
        "IMPORT_SOURCE_URL=" + CATALOG_URL,
        "IMPORT_SOURCE_UDS=", "IMPORT_SOURCE_CA_FILE=", "IMPORT_DELAY_SECONDS=10",
        "# Retain older configuration files in ./archiv only when explicitly enabled.",
        "LITELLM_FREE_ARCHIVE=0",
        "LITELLM_BASE_URL=https://your-litellm.example", "LITELLM_PORT=", "LITELLM_CA_FILE=",
        "LITELLM_ALLOW_HTTP=false",
        "# Optional API metadata-only mode for exactly this existing manager.",
        "IMPORT_PATCH_MANAGED_BY=",
        "# Optional exact free-sync route adoption, preserving existing model IDs.",
        "# Mutually exclusive with IMPORT_PATCH_MANAGED_BY.",
        "IMPORT_ADOPT_MANAGED_BY=",
        "# Remove obsolete imported routes only after successful import/readback.",
        "IMPORT_PRUNE=false",
        "# Optional local prerequisite after import/readback, before the success webhook.",
        '# JSON argv, without a shell: ["/absolute/path/script", "--argument"]',
        "IMPORT_PRE_SUCCESS_COMMAND_JSON=", "IMPORT_PRE_SUCCESS_TIMEOUT_SECONDS=180", "",
        "# Existing OPENAI_V1_* provider used by the twice-daily client refresh.",
        "#default-preset: litellm-free", "LITELLM_FREE_PROVIDER=litellm-free", "",
    ])
