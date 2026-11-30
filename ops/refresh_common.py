#!/usr/bin/env python3
"""Shared discovery and atomic configuration helpers for independent client scripts."""
from __future__ import annotations

import argparse
import base64
from copy import deepcopy
import fcntl
import hashlib
from io import BytesIO
from io import StringIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.request import HTTPRedirectHandler, Request, build_opener

import yaml

# Use the bundled helper when invoked directly from the baked repository.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from llm_model_metadata import parse_catalog, render_model
import llm7_policy


class RefreshError(RuntimeError):
    """Only fixed, credential-free error messages may be reported."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RefreshError("Provider redirects are not accepted")


def discover(environ):
    # Reuse OpenClaw's URL and group parsing, but require a live result.
    sys.path.insert(0, "/usr/local/lib/openclaw-ephemeral")
    from openclaw_ephemeral.providers import discover_openai_v1_providers

    wanted = environ.get("LITELLM_FREE_PROVIDER", "litellm-free").strip()
    matches = []
    for key, value in environ.items():
        match = re.fullmatch(r"OPENAI_V1_PROVIDER(?:_(\d+))?", key)
        if match and value.strip().lower() == wanted.lower():
            matches.append(int(match[1] or 1))
    if len(set(matches)) != 1:
        raise RefreshError("Exactly one matching OPENAI_V1 provider is required")
    selected = matches[0]
    scoped = dict(environ)
    for key in list(scoped):
        match = re.fullmatch(r"OPENAI_V1_(PROVIDER|URL|PORT|KEY|API_KEY_ALIAS|STREAM|DISCOVERY_HEADERS|MODELS)(?:_(\d+))?", key)
        if match and (int(match[2] or 1) != selected or match[1] == "MODELS"):
            del scoped[key]
    opener = build_opener(NoRedirect()).open
    live_models = parse_catalog(None)

    def read_models(request, **kwargs):
        # Keep the metadata before the existing provider parser reduces the
        # response to IDs. No client-package patch or second API call required.
        nonlocal live_models
        with opener(request, **kwargs) as response:
            payload = response.read(8 * 1024 * 1024 + 1)
        if len(payload) > 8 * 1024 * 1024:
            raise RefreshError("Provider response exceeds limit")
        live_models = parse_catalog(json.loads(payload))
        return BytesIO(payload)

    for attempt in range(3):
        live_models = parse_catalog(None)
        providers, warnings = discover_openai_v1_providers(scoped, opener=read_models, timeout=15)
        if (len(providers) == 1 and not warnings and live_models
                and set(providers[0].models) == set(live_models)):
            provider = providers[0]
            return {"id": provider.provider_id, "base_url": provider.base_url,
                    "models": list(provider.models), "key_env": provider.key_env,
                    "metadata": live_models.metadata}
        if attempt < 2:
            time.sleep(attempt + 1)
    raise RefreshError("Live provider discovery failed; existing catalogs retained")


def update_catalog(kind, original, catalog):
    config = deepcopy(original)
    provider, ids = catalog["id"], catalog["models"]
    if not ids:
        raise RefreshError("Empty catalogs are not accepted")
    blocks = (config.get("models", {}).get("providers", {}) if kind == "openclaw"
              else config.get("providers" if kind == "hermes" else "provider", {}))
    block = blocks.get(provider)
    if not isinstance(block, dict):
        raise RefreshError(f"{kind}: provider configuration is missing")
    base = (block.get("baseUrl") or block.get("base_url") or
            block.get("options", {}).get("baseURL") or "").rstrip("/")
    if base != catalog["base_url"].rstrip("/"):
        raise RefreshError(f"{kind}: provider endpoint differs from injected environment")
    if kind == "openclaw":
        rows = {row["id"]: row for row in block.get("models", [])}
        block["models"] = [render_model(kind, model, catalog["metadata"].get(model, {}), rows.get(model))
                           for model in ids]
        for name in ids:
            caps = catalog["metadata"].get(name, {}).get("llm7") if name.startswith("llm7/") else None
            if caps is None:
                continue
            key = provider + "/" + name
            policies = config.get("tools", {}).get("byProvider", {})
            managed_deny = ["image", "vision_analyze"]
            if not caps["vision"]:
                policies = config.setdefault("tools", {}).setdefault("byProvider", {})
                deny = policies.setdefault(key, {}).setdefault("deny", [])
                deny.extend(tool for tool in managed_deny if tool not in deny)
            elif policies.get(key) == {"deny": managed_deny}:
                policies.pop(key)
        agents = config.get("agents", {})
        for agent in [agents.get("defaults", {}), *agents.get("entries", {}).values()]:
            if isinstance(agent.get("models"), dict):
                allowed = agent["models"]
                previous = dict(allowed)
                for key in list(allowed):
                    if key.startswith(provider + "/"):
                        del allowed[key]
                for model in ids:
                    key = provider + "/" + model
                    allowed[key] = previous.get(key, {})
    else:
        previous = block.get("models", {})
        block["models"] = {model: render_model(kind, model, catalog["metadata"].get(model, {}), previous.get(model))
                           for model in ids}
        if kind == "hermes" and config.get("model", {}).get("provider") == provider:
            config["model"]["available"] = list(ids)
        if kind == "hermes":
            policies = {name: catalog["metadata"].get(name, {}).get("llm7") for name in ids
                        if name.startswith("llm7/")}
            if any(policies.values()):
                overrides = config.setdefault("model_overrides", {}).setdefault("custom:" + provider, {})
                for name, caps in policies.items():
                    if caps is not None:
                        overrides.setdefault(name, {}).update(supports_tools=caps["tools"], supports_vision=caps["vision"])
                plugins = config.setdefault("plugins", {})
                enabled = plugins.setdefault("enabled", [])
                if "litellm-free-llm7" not in enabled and "litellm-free-llm7" not in (plugins.get("disabled") or []):
                    enabled.append("litellm-free-llm7")
    return config


def paths(environ):
    home = Path(environ.get("HOME") or "/root")
    claw_home = environ.get("OPENCLAW_STATE_DIR") or environ.get("OPENCLAW_HOME") or home / ".openclaw"
    return {
        "openclaw": Path(environ.get("OPENCLAW_CONFIG") or environ.get("OPENCLAW_CONFIG_PATH") or Path(claw_home) / "openclaw.json").resolve(),
        "hermes": Path(environ.get("HERMES_CONFIG_PATH") or Path(environ.get("HERMES_HOME") or home / ".hermes") / "config.yaml").resolve(),
        "opencode": Path(environ.get("OPENCODE_CONFIG") or environ.get("OPENCODE_CONFIG_PATH") or home / ".config/opencode/opencode.json").resolve(),
    }


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous = path.stat() if path.exists() else None
    fd, temporary = tempfile.mkstemp(prefix=".model-refresh-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), previous.st_mode & 0o777 if previous else 0o600)
            if previous and os.geteuid() == 0:
                os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def openclaw_metadata_path(environ, catalog):
    """Find the metadata contract published by the installed provider extension."""
    state = Path(environ.get("OPENCLAW_STATE_DIR") or environ.get("OPENCLAW_CONFIG_DIR")
                 or paths(environ)["openclaw"].parent)
    descriptor = state / "generated-plugins" / "ephemeral-openai-v1" / "providers.json"
    if not descriptor.is_file():
        return None
    for spec in json.loads(descriptor.read_bytes()):
        if spec["id"] == catalog["id"] and spec.get("catalogMetadataPath"):
            target = state / "model-catalog-metadata" / (spec["id"] + ".json")
            if (target.parent != state / "model-catalog-metadata"
                    or spec["catalogMetadataPath"] != str(target)
                    or spec["baseUrl"].rstrip("/") != catalog["base_url"].rstrip("/")):
                raise RefreshError("OpenClaw discovery descriptor differs from the injected provider")
            return target
    return None


def optional_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def plan_configs(environ, catalog, kinds=None):
    plans, results = [], {}
    for kind, path in paths(environ).items():
        if kinds is not None and kind not in kinds:
            continue
        if not path.is_file():
            raise RefreshError(f"{kind}: configuration is not ready")
        before = path.read_bytes()
        original = yaml.safe_load(before) if kind == "hermes" else json.loads(before)
        metadata_path = openclaw_metadata_path(environ, catalog) if kind == "openclaw" else None
        # Validate the configured endpoint and render the same model capabilities
        # used by older installations. Native discovery owns the live inventory.
        updated = update_catalog(kind, original, catalog)
        if metadata_path:
            rows = {}
            for model in catalog["models"]:
                fields = render_model(kind, model, catalog["metadata"].get(model, {}))
                rows[model] = {k: v for k, v in fields.items() if k not in {"id", "name"}}
            payload = {"provider": catalog["id"], "baseUrl": catalog["base_url"], "models": rows}
            saved = optional_bytes(metadata_path)
            content = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode()
            plans.append((metadata_path, saved, content))
            updated = original
        changed = updated != original
        after = before
        if changed and kind == "hermes":
            try:
                from ruamel.yaml import YAML
            except ImportError:
                after = yaml.safe_dump(updated, sort_keys=False, allow_unicode=True).encode()
            else:
                codec = YAML()
                codec.preserve_quotes = True
                document = codec.load(before)
                provider = catalog["id"]
                document["providers"][provider]["models"] = updated["providers"][provider]["models"]
                for key in ("model_overrides", "plugins"):
                    if updated.get(key) != original.get(key):
                        document[key] = updated[key]
                if updated.get("model") != original.get("model"):
                    document["model"]["available"] = updated["model"]["available"]
                output = StringIO()
                codec.dump(document, output)
                after = output.getvalue().encode()
                if yaml.safe_load(after) != updated:
                    raise RefreshError("Hermes YAML round trip changed other settings")
        elif changed:
            after = (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode()
        plans.append((path, before, after))
        results[kind] = {"models": len(catalog["models"]), "changed": changed}
        if metadata_path:
            results[kind]["changed"] = saved != content
        if kind == "openclaw":
            selection = original.get("agents", {}).get("defaults", {}).get("model", {})
            refs = ([selection] if isinstance(selection, str) else
                    [selection.get("primary"), *selection.get("fallbacks", [])])
            prefix = catalog["id"] + "/"
            missing = [ref for ref in refs if isinstance(ref, str) and ref.startswith(prefix)
                       and ref[len(prefix):] not in catalog["models"]]
            if missing:
                results[kind]["unavailable_selections_retained"] = missing
    return plans, results


def install_hermes_policy(environ, catalog):
    if not any(row.get("llm7") for row in catalog["metadata"].values()):
        return
    home = Path(environ.get("HERMES_HOME") or paths(environ)["hermes"].parent)
    directory = home / "plugins/litellm-free-llm7"
    source = Path(llm7_policy.__file__).parent
    for name in ("__init__.py", "plugin.yaml"):
        target = directory / name
        data = (source / name).read_bytes()
        if not target.is_file() or target.read_bytes() != data:
            atomic_write(target, data)


def commit_plans(plans):
    for path, before, _ in plans:
        if optional_bytes(path) != before:
            raise RefreshError("Client config changed during discovery; retry required")
    for path, before, after in plans:
        if before != after:
            if optional_bytes(path) != before:
                raise RefreshError("Client config changed during commit; retry required")
            atomic_write(path, after)


def command(argv, *, timeout=120):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RefreshError(f"{argv[0]} did not complete") from exc
    if result.returncode:
        raise RefreshError(f"{argv[0]} failed")
    return result.stdout


def running(service):
    return subprocess.run(["systemctl", "is-active", "--quiet", service],
                          capture_output=True, timeout=10).returncode == 0


def opencode_request(environ, path, method="GET", data=None):
    port = int(environ.get("OPENCODE_API_PORT") or 4096)
    if not 1 <= port <= 65535:
        raise RefreshError("Invalid OpenCode port")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    password = environ.get("OPENCODE_SERVER_PASSWORD", "")
    if password:
        username = environ.get("OPENCODE_SERVER_USERNAME") or "opencode"
        headers["Authorization"] = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()
    return Request(f"http://127.0.0.1:{port}{path}", headers=headers, method=method, data=data)


def reload_opencode(environ):
    # Reload instances/config without rebinding the HTTP socket. Restarting a
    # wildcard listener can collide with same-port Tailscale Serve listeners.
    try:
        # Global config is cached separately from instances. An empty patch
        # reads our updated file and invalidates that cache without changing
        # any configuration values (only native JSON formatting may change).
        with build_opener(NoRedirect()).open(
                opencode_request(environ, "/global/config", "PATCH", b"{}"), timeout=30) as response:
            response.read(8 * 1024 * 1024 + 1)
        with build_opener(NoRedirect()).open(
                opencode_request(environ, "/global/dispose", "POST"), timeout=30) as response:
            if json.load(response) is not True:
                raise RefreshError("OpenCode reload was not acknowledged")
    except RefreshError:
        raise
    except Exception as exc:
        raise RefreshError("OpenCode API reload failed") from exc


def verify_opencode(environ, catalog):
    request = opencode_request(environ, "/provider")
    opener = build_opener(NoRedirect()).open
    for attempt in range(15):
        try:
            with opener(request, timeout=3) as response:
                payload = response.read(8 * 1024 * 1024 + 1)
            if len(payload) > 8 * 1024 * 1024:
                raise RefreshError("OpenCode response exceeds limit")
            rows = json.loads(payload)["all"]
            actual = next(row["models"] for row in rows if row["id"] == catalog["id"])
            expected = {model: render_model("opencode", model, catalog["metadata"].get(model, {})).get("limit", {})
                        for model in catalog["models"]}
            if set(actual) == set(catalog["models"]) and all(
                    all(actual[model].get("limit", {}).get(key) == value
                        for key, value in expected.get(model, {}).items() if key in ("context", "output"))
                    for model in catalog["models"]):
                return
        except Exception:
            pass
        if attempt < 14:
            time.sleep(1)
    raise RefreshError("Running OpenCode API did not load the current catalog")


def hermes_python():
    """Return Hermes' isolated interpreter, never the system Python by default."""
    candidates = [
        os.environ.get("HERMES_PYTHON"),
        "/usr/local/lib/hermes-agent/.venv/bin/python",
        "/usr/local/lib/hermes-runtime/hermes-agent/.venv/bin/python",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    # Hermes records its active bare-metal venv when it installs or upgrades.
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    installs = list((home / "installs").glob("*/facts.json"))
    if len(installs) == 1:
        facts = json.loads(installs[0].read_text())
        environment = facts.get("packages", {}).get("venv", {}).get("environment")
        if environment:
            python = Path(environment) / "bin/python"
            if python.is_file() and os.access(python, os.X_OK):
                return str(python)
    return sys.executable


def verify_hermes(catalog):
    # Use Hermes' own provider normalization (the model picker's input), not
    # merely the YAML shape. Hermes' dependencies live in its uv-managed venv;
    # invoking the system Python makes imports such as ruamel.yaml disappear.
    code = (
        "import sys,json; from pathlib import Path; "
        "sys.path[:0]=[p for p in ('/usr/local/lib/hermes-agent','/opt/hermes') "
        "if (Path(p)/'hermes_cli').is_dir()]; "
        "from hermes_cli.config_providers import get_compatible_custom_providers; "
        "rows=get_compatible_custom_providers(); "
        "print(json.dumps(next(row['models'] for row in rows "
        "if row.get('provider_key')==sys.argv[1])))"
    )
    actual = json.loads(command([hermes_python(), "-c", code, catalog["id"]]))
    if sorted(actual) != sorted(catalog["models"]) or any(
            any(actual[model].get(key) != value for key, value in render_model(
                "hermes", model, catalog["metadata"].get(model, {})).items())
            for model in catalog["models"]):
        raise RefreshError("Hermes native model catalog differs from the live provider")


def catalog_digest(catalog):
    return hashlib.sha256(json.dumps(
        [catalog["id"], catalog["base_url"], catalog["models"], catalog["metadata"]],
        sort_keys=True).encode()).hexdigest()


def run_single(kind, environ, catalog, update_runtime, *, force_reload=False):
    """Update only this client's config and runtime; other clients are not required."""
    catalog = llm7_policy.enrich_catalog(catalog if catalog is not None else discover(environ))
    runtime = Path(environ.get("REFRESH_RUNTIME_DIR") or "/var/lib/litellm-free")
    runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    status = runtime / (kind + ".status.json")
    with (runtime / (kind + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefreshError(f"{kind}: another refresh is running") from None
        report = {}
        try:
            plans, clients = plan_configs(environ, catalog, kinds=(kind,))
            if kind == "hermes":
                install_hermes_policy(environ, catalog)
            previous = json.loads(status.read_text()) if status.is_file() else {}
            digest = catalog_digest(catalog)
            needs_reload = (force_reload or clients[kind]["changed"]
                            or previous.get("catalog_sha256") != digest
                            or previous.get("status") != "ok")
            report = {"status": "pending", "client": kind, "provider": catalog["id"],
                      "catalog_sha256": digest, **clients[kind]}
            atomic_write(status, (json.dumps(report) + "\n").encode())
            commit_plans(plans)
            # Hermes reads this catalog on the next /model request; its native
            # config loader is verifiable without a running messaging gateway.
            if kind != "hermes" and not running(kind + ".service"):
                raise RefreshError(f"{kind}: service is not running")
            report["runtime"] = update_runtime(environ, catalog, needs_reload)
            for path, _, after in plans:
                if yaml.safe_load(path.read_bytes()) != yaml.safe_load(after):
                    raise RefreshError(f"{kind}: config changed during refresh")
            report["status"] = "ok"
        except Exception as exc:
            report.update(status="error", error=str(exc) if isinstance(exc, RefreshError) else type(exc).__name__)
            atomic_write(status, (json.dumps(report) + "\n").encode())
            raise
        atomic_write(status, (json.dumps(report) + "\n").encode())
        return report


def client_main(kind, update_runtime, argv=None):
    parser = argparse.ArgumentParser(description=f"Refresh the {kind} litellm-free catalog only.")
    parser.add_argument("--catalog-stdin", action="store_true",
                        help="Use the orchestrator's live catalog snapshot from stdin")
    parser.add_argument("--reload", action="store_true", help="Retry a pending runtime reload")
    args = parser.parse_args(argv)
    try:
        catalog = json.load(sys.stdin) if args.catalog_stdin else None
        report = run_single(kind, dict(os.environ), catalog, update_runtime, force_reload=args.reload)
    except Exception as exc:
        print(json.dumps({"status": "error", "client": kind,
                          "error": str(exc) if isinstance(exc, RefreshError) else type(exc).__name__}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0
