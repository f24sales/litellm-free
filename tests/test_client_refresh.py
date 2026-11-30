"""Model-only refresh contract: all clients, removals, retries and preservation."""
from copy import deepcopy
import importlib.util
from importlib.machinery import SourceFileLoader
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.request import Request

import yaml

OPS = Path(__file__).resolve().parents[1] / "ops"
sys.path.insert(0, str(OPS))
import refresh_common as refresh
import refresh_models as orchestrator


def load_client(kind):
    loader = SourceFileLoader("refresh_client_" + kind, str(OPS / orchestrator.CLIENT_SCRIPTS[kind]))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    client = importlib.util.module_from_spec(spec)
    loader.exec_module(client)
    return client

CATALOG = {"id": "litellm-free", "base_url": "https://proxy.test:2001/v1",
           "key_env": "OPENAI_V1_KEY_3", "models": ["keep", "new"],
           "metadata": {"keep": {"context": 16384, "output": 4096},
                        "new": {"context": 65536, "output": 8192}}}


def configs():
    return {
        "openclaw": {"models": {"providers": {"litellm-free": {
            "baseUrl": CATALOG["base_url"], "apiKey": {"source": "env", "id": "OPENAI_V1_KEY_3"},
            "models": [{"id": "keep", "contextWindow": 8192}, {"id": "old"}]}}},
            "agents": {"defaults": {"model": {"primary": "litellm-free/keep"},
                       "models": {"litellm-free/keep": {"alias": "preferred"}, "litellm-free/old": {}, "other/model": {}}}},
            "plugins": {"entries": {"voice": {"enabled": True}}}},
        "hermes": {"providers": {"litellm-free": {
            "base_url": CATALOG["base_url"], "key_env": "OPENAI_V1_KEY_3",
            "models": {"keep": {"context_length": 8192}, "old": {}}}},
            "model": {"provider": "litellm-free", "default": "keep", "available": ["old"]},
            "tts": {"provider": "azure-speech"}, "stt": {"provider": "mai-transcribe"},
            "plugins": {"enabled": ["safrano-voice"]}, "mcp_servers": {"existing": {}}},
        "opencode": {"provider": {"litellm-free": {
            "options": {"baseURL": CATALOG["base_url"], "apiKey": "{env:OPENAI_V1_KEY_3}"},
            "models": {"keep": {"limit": {"context": 8192}}, "old": {}}}},
            "model": "other/native", "mcp": {"existing": {}}, "agent": {"custom": {}}},
    }


class RefreshTests(unittest.TestCase):
    def setUp(self):
        native = patch.object(refresh, "verify_hermes")
        self.hermes_verifier = native.start()
        self.addCleanup(native.stop)
        api_reload = patch.object(refresh, "reload_opencode")
        self.opencode_reload = api_reload.start()
        self.addCleanup(api_reload.stop)
        cli = patch.object(refresh, "command", return_value="")
        self.openclaw_cli = cli.start()
        self.addCleanup(cli.stop)
        self.clients = {kind: load_client(kind) for kind in orchestrator.CLIENT_SCRIPTS}
        gateway = patch.object(self.clients["openclaw"], "update_runtime", return_value="gateway_catalog_verified")
        self.gateway_verifier = gateway.start()
        self.addCleanup(gateway.stop)
        children = patch.object(orchestrator, "run_client", side_effect=self.run_client)
        self.child_runner = children.start()
        self.addCleanup(children.stop)

    def run_client(self, kind, env, catalog, reload_required):
        return refresh.run_single(kind, env, catalog, self.clients[kind].update_runtime,
                                  force_reload=reload_required)

    def test_hermes_native_catalog_refresh_does_not_require_gateway(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            with patch.object(refresh, "running", return_value=False):
                result = refresh.run_single("hermes", env, CATALOG,
                                            self.clients["hermes"].update_runtime)
            self.assertEqual(result["runtime"], "native_catalog_verified")
            self.hermes_verifier.assert_called_once_with(CATALOG)

    def test_hermes_python_prefers_hermes_runtime(self):
        with tempfile.TemporaryDirectory() as raw:
            interpreter = Path(raw) / "hermes-python"
            interpreter.write_text("#!/bin/sh\n")
            interpreter.chmod(0o700)
            with patch.dict(os.environ, {"HERMES_PYTHON": str(interpreter)}):
                self.assertEqual(refresh.hermes_python(), str(interpreter))

    def test_add_remove_idempotence_and_unrelated_settings(self):
        for kind, original in configs().items():
            before = deepcopy(original)
            after = refresh.update_catalog(kind, original, CATALOG)
            self.assertEqual(original, before)
            block = after["models"]["providers"]["litellm-free"] if kind == "openclaw" else after[
                "providers" if kind == "hermes" else "provider"]["litellm-free"]
            actual = {r["id"] for r in block["models"]} if kind == "openclaw" else set(block["models"])
            self.assertEqual(actual, {"keep", "new"})
            self.assertEqual(refresh.update_catalog(kind, after, CATALOG), after)
            for field in ("plugins", "tts", "stt", "mcp", "mcp_servers", "agent"):
                self.assertEqual(after.get(field), before.get(field))
            if kind == "openclaw":
                self.assertEqual(block["models"][0]["contextWindow"], 16384)
                self.assertEqual(block["models"][0]["maxTokens"], 4096)
                self.assertNotIn("litellm-free/old", after["agents"]["defaults"]["models"])
                self.assertEqual(after["agents"]["defaults"]["model"], before["agents"]["defaults"]["model"])
            elif kind == "hermes":
                self.assertEqual(block["models"]["keep"]["context_length"], 16384)
                self.assertEqual(block["models"]["keep"]["max_completion_tokens"], 4096)
                self.assertEqual(after["model"]["available"], ["keep", "new"])
                self.assertEqual(after["model"]["default"], "keep")
            else:
                self.assertEqual(block["models"]["keep"]["limit"], {"context": 16384, "output": 4096})

    def test_discovery_keeps_metadata_with_unpatched_id_only_client_parser(self):
        payload = {"data": [{"id": "keep", "max_input_tokens": 65536,
                             "max_output_tokens": 8192}]}

        def id_only_discovery(environ, *, opener, timeout):
            self.assertNotIn("OPENAI_V1_PROVIDER", environ)
            self.assertNotIn("OPENAI_V1_MODELS_3", environ)
            request = Request(CATALOG["base_url"] + "/models")
            with opener(request, timeout=timeout) as response:
                ids = tuple(row["id"] for row in json.load(response)["data"])
            return ((SimpleNamespace(provider_id="litellm-free", models=ids,
                                     base_url=CATALOG["base_url"], key_env="OPENAI_V1_KEY_3"),), ())

        provider_module = SimpleNamespace(discover_openai_v1_providers=id_only_discovery)
        env = {"OPENAI_V1_PROVIDER": "other", "OPENAI_V1_PROVIDER_3": "litellm-free",
               "OPENAI_V1_MODELS_3": "stale"}
        with patch.dict(sys.modules, {"openclaw_ephemeral.providers": provider_module}), \
             patch.object(refresh, "build_opener") as opener, patch.object(refresh.time, "sleep"):
            opener.return_value.open.side_effect = lambda *a, **k: BytesIO(json.dumps(payload).encode())
            catalog = refresh.discover(env)
            self.assertEqual(catalog["models"], ["keep"])
            self.assertEqual(catalog["metadata"], {"keep": {"context": 65536, "output": 8192}})
            self.assertEqual(opener.return_value.open.call_count, 1)
            payload["data"] = []
            with self.assertRaises(refresh.RefreshError):
                refresh.discover(env)

    def test_metadata_only_change_updates_configs_digest_and_reload(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            status = Path(raw) / "status.json"
            changed = deepcopy(CATALOG)
            changed["metadata"]["keep"]["context"] = 32768
            with patch.object(refresh, "discover", side_effect=[CATALOG, changed, changed]), \
                 patch.object(refresh, "running", return_value=True), \
                 patch.object(refresh, "verify_opencode"):
                first = orchestrator.refresh(env, status)
                second = orchestrator.refresh(env, status)
                third = orchestrator.refresh(env, status)
            self.assertNotEqual(first["catalog_sha256"], second["catalog_sha256"])
            self.assertEqual(second["catalog_sha256"], third["catalog_sha256"])
            self.assertTrue(all(row["changed"] for row in second["clients"].values()))
            self.assertTrue(all(not row["changed"] for row in third["clients"].values()))
            self.assertEqual(self.opencode_reload.call_count, 2)

    def test_api_ids_without_current_limits_cannot_pass_verification(self):
        rows = {model: {"limit": {"context": 8192, "output": 4096}} for model in CATALOG["models"]}
        with patch.object(refresh, "build_opener") as opener, patch.object(refresh.time, "sleep"):
            opener.return_value.open.side_effect = lambda *a, **k: BytesIO(json.dumps(
                {"all": [{"id": CATALOG["id"], "models": rows}]}).encode())
            with self.assertRaises(refresh.RefreshError):
                refresh.verify_opencode({}, CATALOG)
            for model in rows:
                rows[model]["limit"] = CATALOG["metadata"][model]
            refresh.verify_opencode({}, CATALOG)

    def test_unavailable_fallback_is_reported_not_replaced(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            path = refresh.paths(env)["openclaw"]
            config = json.loads(path.read_text())
            config["agents"]["defaults"]["model"]["fallbacks"] = ["litellm-free/old", "other/native"]
            path.write_text(json.dumps(config))
            plans, results = refresh.plan_configs(env, CATALOG)
            self.assertEqual(results["openclaw"]["unavailable_selections_retained"], ["litellm-free/old"])
            after = json.loads(plans[0][2])
            self.assertEqual(after["agents"]["defaults"]["model"], config["agents"]["defaults"]["model"])

    def test_empty_or_mismatched_catalog_is_rejected(self):
        for kind, original in configs().items():
            for change in ({"models": []}, {"base_url": "https://wrong.test/v1"}, {"id": "missing"}):
                with self.assertRaises(refresh.RefreshError):
                    refresh.update_catalog(kind, original, {**CATALOG, **change})

    def test_same_endpoint_other_credentials_are_untouched(self):
        original = configs()["opencode"]
        original["provider"]["litellm"] = deepcopy(original["provider"]["litellm-free"])
        original["provider"]["litellm"]["options"]["apiKey"] = "{env:OPENAI_V1_KEY}"
        after = refresh.update_catalog("opencode", original, CATALOG)
        self.assertEqual(after["provider"]["litellm"], original["provider"]["litellm"])

    def setup_files(self, root):
        env = {"HOME": str(root), "REFRESH_RUNTIME_DIR": str(root / "runtime")}
        for kind, path in refresh.paths(env).items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(yaml.safe_dump(configs()[kind]) if kind == "hermes" else json.dumps(configs()[kind]))
            path.chmod(0o600)
        return env

    def test_extension_updates_metadata_without_rewriting_gateway_config(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            config = refresh.paths(env)["openclaw"]
            descriptor = config.parent / "generated-plugins/ephemeral-openai-v1/providers.json"
            target = config.parent / "model-catalog-metadata/litellm-free.json"
            descriptor.parent.mkdir(parents=True)
            descriptor.write_text(json.dumps([{"id": CATALOG["id"], "baseUrl": CATALOG["base_url"],
                                               "catalogMetadataPath": str(target)}]))
            before = config.read_bytes()
            plans, _ = refresh.plan_configs(env, CATALOG, kinds=("openclaw",))
            refresh.commit_plans(plans)
            self.assertEqual(config.read_bytes(), before)
            self.assertEqual(json.loads(target.read_bytes())["models"]["keep"]["contextWindow"], 16384)
            smaller = {**CATALOG, "models": ["new"]}
            plans, _ = refresh.plan_configs(env, smaller, kinds=("openclaw",))
            refresh.commit_plans(plans)
            self.assertEqual(set(json.loads(target.read_bytes())["models"]), {"new"})

    def test_all_files_validated_before_any_write(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            paths = refresh.paths(env)
            before = paths["openclaw"].read_bytes()
            paths["opencode"].write_text('{"provider": {}}')
            with self.assertRaises(refresh.RefreshError):
                refresh.plan_configs(env, CATALOG)
            self.assertEqual(paths["openclaw"].read_bytes(), before)

    def test_concurrent_writer_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            plans, _ = refresh.plan_configs(env, CATALOG)
            plans[-1][0].write_text("newer data")
            with self.assertRaisesRegex(refresh.RefreshError, "changed"):
                refresh.commit_plans(plans)
            self.assertEqual(plans[0][0].read_bytes(), plans[0][1])

    def test_refresh_reloads_then_identical_refresh_does_not_restart(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            status = Path(raw) / "status.json"
            with patch.object(refresh, "discover", return_value=CATALOG), \
                 patch.object(refresh, "running", return_value=True), \
                 patch.object(refresh, "verify_opencode") as verify, \
                 patch.object(self.clients["openclaw"], "update_runtime", return_value="gateway_catalog_verified") as command:
                result = orchestrator.refresh(env, status)
                self.assertEqual(result["status"], "ok")
                command.assert_called_once()
                self.assertEqual(command.call_args.args[1], CATALOG)
                self.opencode_reload.assert_called_once_with(env)
                verify.assert_called_once()
                for path in refresh.paths(env).values():
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                command.reset_mock()
                result = orchestrator.refresh(env, status)
                self.assertEqual(result["status"], "ok")
                command.assert_called_once()
                self.assertEqual(command.call_args.args[1], CATALOG)
                self.assertTrue(all(not c["changed"] for c in result["clients"].values()))

    def test_failed_reload_is_retried_with_identical_catalog(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            status = Path(raw) / "status.json"
            with patch.object(refresh, "discover", return_value=CATALOG), \
                 patch.object(refresh, "running", return_value=True), \
                 patch.object(refresh, "verify_opencode"), \
                 patch.object(refresh, "reload_opencode", side_effect=refresh.RefreshError("failed")):
                with self.assertRaises(refresh.RefreshError):
                    orchestrator.refresh(env, status)
            self.assertEqual(set(json.loads(status.read_text())["pending_services"]), {"opencode"})
            with patch.object(refresh, "discover", return_value=CATALOG), \
                 patch.object(refresh, "running", return_value=True), \
                 patch.object(refresh, "verify_opencode"), \
                 patch.object(self.clients["openclaw"], "update_runtime", return_value="gateway_catalog_verified") as command:
                result = orchestrator.refresh(env, status)
                self.assertEqual(result["status"], "ok")
                command.assert_called_once()
                self.assertEqual(command.call_args.args[1], CATALOG)

    def test_api_mismatch_cannot_report_success(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            status = Path(raw) / "status.json"
            with patch.object(refresh, "discover", return_value=CATALOG), \
                 patch.object(refresh, "running", return_value=True), \
                 patch.object(refresh, "command"), \
                 patch.object(refresh, "verify_opencode", side_effect=refresh.RefreshError("stale API")):
                with self.assertRaisesRegex(refresh.RefreshError, "stale API"):
                    orchestrator.refresh(env, status)
            self.assertNotEqual(json.loads(status.read_text())["status"], "ok")

    def test_failed_discovery_retains_all_configs(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            before = {p: p.read_bytes() for p in refresh.paths(env).values()}
            with patch.object(refresh, "discover", side_effect=refresh.RefreshError("offline")):
                with self.assertRaises(refresh.RefreshError):
                    orchestrator.refresh(env, Path(raw) / "status.json")
            for path, content in before.items():
                self.assertEqual(path.read_bytes(), content)

    def test_standalone_scripts_update_only_their_client_without_other_configs(self):
        for kind, script in self.clients.items():
            with self.subTest(client=kind), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                env = {"HOME": raw, "REFRESH_RUNTIME_DIR": str(root / "runtime")}
                target = refresh.paths(env)[kind]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(yaml.safe_dump(configs()[kind]) if kind == "hermes" else json.dumps(configs()[kind]))
                with patch.object(refresh, "running", side_effect=lambda service: service == kind + ".service"), \
                     patch.object(refresh, "verify_opencode"):
                    report = refresh.run_single(kind, env, CATALOG, script.update_runtime)
                self.assertEqual(report["status"], "ok")
                for other, path in refresh.paths(env).items():
                    if other != kind:
                        self.assertFalse(path.exists())
                updated = yaml.safe_load(target.read_text())
                block = (updated["models"]["providers"]["litellm-free"] if kind == "openclaw" else
                         updated["providers" if kind == "hermes" else "provider"]["litellm-free"])
                models = {row["id"] for row in block["models"]} if kind == "openclaw" else set(block["models"])
                self.assertEqual(models, set(CATALOG["models"]))

    def test_failed_openclaw_does_not_prevent_other_client_updates(self):
        with tempfile.TemporaryDirectory() as raw:
            env = self.setup_files(Path(raw))
            status = Path(raw) / "status.json"
            with patch.object(refresh, "discover", return_value=CATALOG), \
                 patch.object(refresh, "running", return_value=True), \
                 patch.object(refresh, "verify_opencode"), \
                 patch.object(self.clients["openclaw"], "update_runtime", side_effect=refresh.RefreshError("openclaw refresh failed")):
                with self.assertRaisesRegex(refresh.RefreshError, "openclaw refresh failed"):
                    orchestrator.refresh(env, status)
            report = json.loads(status.read_text())
            self.assertEqual(report["pending_services"], ["openclaw"])
            self.assertEqual(report["clients"]["opencode"]["runtime"], "api_verified")
            self.assertEqual(report["clients"]["hermes"]["runtime"], "native_catalog_verified")

    def test_scripts_are_executable_and_have_standalone_help(self):
        for name in orchestrator.CLIENT_SCRIPTS.values():
            path = OPS / name
            self.assertTrue(path.stat().st_mode & 0o111)
            result = subprocess.run([str(path), "--help"], capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--catalog-stdin", result.stdout)


class ScriptLaunchTests(unittest.TestCase):
    def test_orchestrator_starts_the_three_sibling_scripts_with_the_same_snapshot(self):
        for kind, name in orchestrator.CLIENT_SCRIPTS.items():
            with self.subTest(client=kind), patch.object(orchestrator.subprocess, "run") as run:
                run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(
                    {"status": "ok", "client": kind, "runtime": "updated"}))
                orchestrator.run_client(kind, {"TASK_SETTING": "retained"}, CATALOG, True)
                argv = run.call_args.args[0]
                self.assertEqual(argv, [sys.executable, str(OPS / name), "--catalog-stdin", "--reload"])
                self.assertEqual(json.loads(run.call_args.kwargs["input"]), CATALOG)
                self.assertEqual(run.call_args.kwargs["env"]["TASK_SETTING"], "retained")



class OpenClawGatewayTests(unittest.TestCase):
    def setUp(self):
        self.client = load_client("openclaw")
        self.payload = {"count": 2, "models": [
            {"key": "litellm-free/" + model, "contextWindow": CATALOG["metadata"][model]["context"],
             "tags": ["configured"]} for model in CATALOG["models"]]}

    def response(self, payload=None, stderr="", code=0):
        return SimpleNamespace(returncode=code, stdout=json.dumps(self.payload if payload is None else payload), stderr=stderr)

    def test_provider_scoped_gateway_refresh_rejects_stale_inventory(self):
        rows = [{"provider": "litellm-free", "id": name, "contextWindow": meta["context"]}
                for name, meta in CATALOG["metadata"].items()]
        data = {"models": rows, "providerOutcomes": [{"provider": "litellm-free", "status": "ready"}]}
        pending = {"models": [], "pendingProviders": ["litellm-free"]}
        data.update(refreshFailed=True, refreshFailures=[{"acquisition": "native"}],
                    pendingProviders=["other"])
        with patch.object(refresh, "openclaw_metadata_path", return_value=Path("metadata")), \
             patch.object(self.client.subprocess, "run", side_effect=[self.response(pending),
                                                                      self.response(data)]) as call, \
             patch.object(self.client.time, "sleep"):
            self.assertEqual(self.client.update_runtime({}, CATALOG, True), "gateway_catalog_verified")
            first, second = (invocation.args[0] for invocation in call.call_args_list)
            self.assertEqual(first[:4], ["openclaw", "gateway", "call", "models.list"])
            self.assertEqual(json.loads(first[5]), {"provider": "litellm-free", "view": "all",
                                                     "includeDetails": True, "refresh": True})
            self.assertNotIn("refresh", json.loads(second[5]))
        rows.append({"provider": "litellm-free", "id": "removed"})
        self.assertFalse(self.client.native_catalog_matches(data, CATALOG))

    def test_verifies_gateway_without_global_discovery(self):
        with patch.object(self.client.subprocess, "run", return_value=self.response()) as run:
            self.assertEqual(self.client.update_runtime({}, CATALOG, True), "gateway_catalog_verified")
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["openclaw", "models", "list", "--provider", "litellm-free", "--json"])
        self.assertEqual(run.call_args.kwargs["timeout"], 45)

    def test_waits_for_hot_reload_after_handshake_error_and_stale_catalog(self):
        stale = deepcopy(self.payload)
        stale["models"][0]["contextWindow"] = 1
        with patch.object(self.client.subprocess, "run", side_effect=[
                self.response(stderr="Opening handshake has timed out", code=1),
                self.response(stale), self.response()]) as run, patch.object(self.client.time, "sleep"):
            self.assertEqual(self.client.update_runtime({}, CATALOG, True), "gateway_catalog_verified")
            self.assertEqual(run.call_count, 3)

    def test_models_without_published_context_do_not_invent_a_limit(self):
        catalog = deepcopy(CATALOG)
        catalog["metadata"] = {}
        self.assertTrue(self.client.catalog_matches(self.payload, catalog))

    def test_gateway_google_alias_can_collapse_two_configured_routes(self):
        stable = "google/gemini-3.1-flash-lite"
        preview = stable + "-preview"
        catalog = {**CATALOG, "models": [stable, preview], "metadata": {}}
        payload = {"count": 1, "models": [
            {"key": "litellm-free/" + stable, "tags": ["configured"]}]}
        self.assertTrue(self.client.catalog_matches(payload, catalog))
        self.assertEqual(catalog["models"], [stable, preview])
        for models in ([preview], [preview, stable]):
            with self.subTest(models=models):
                self.assertTrue(self.client.catalog_matches(payload, {**catalog, "models": models}))

    def test_google_alias_preserves_missing_and_metadata_checks(self):
        stable = "google/gemini-3.1-flash-lite"
        preview = stable + "-preview"
        catalog = {**CATALOG, "models": [stable, preview],
                   "metadata": {stable: {"context": 16384}, preview: {"context": 32768}}}
        payload = {"count": 1, "models": [
            {"key": "litellm-free/" + stable, "contextWindow": 16384, "tags": ["configured"]}]}
        for models in ([stable, preview], [preview, stable]):
            self.assertFalse(self.client.catalog_matches(payload, {**catalog, "models": models}))
        catalog["metadata"] = {}
        self.assertFalse(self.client.catalog_matches({"count": 0, "models": []}, catalog))
        payload["models"][0]["tags"] = ["missing"]
        self.assertFalse(self.client.catalog_matches(payload, catalog))

    def test_alias_does_not_hide_other_preview_models_or_literal_routes(self):
        stable = "google/gemini-3.1-flash-lite"
        preview = stable + "-preview"
        catalog = {**CATALOG, "models": [stable, preview], "metadata": {}}
        payload = {"count": 2, "models": [
            {"key": "litellm-free/" + model, "tags": ["configured"]}
            for model in catalog["models"]]}
        self.assertTrue(self.client.catalog_matches(payload, catalog))
        catalog["models"].append("google/some-other-model-preview")
        self.assertFalse(self.client.catalog_matches(payload, catalog))

    def test_missing_extra_duplicate_and_wrong_context_models_fail(self):
        for change in ("missing", "extra", "duplicate", "context", "placeholder"):
            payload = deepcopy(self.payload)
            if change == "missing": payload["models"].pop()
            if change == "extra":
                payload["models"].append({"key": "litellm-free/obsolete", "tags": ["configured"]})
                payload["count"] += 1
            if change == "duplicate": payload["models"][1] = payload["models"][0]
            if change == "context": payload["models"][0]["contextWindow"] = 1
            if change == "placeholder": payload["models"][0]["tags"] = ["missing"]
            with self.subTest(change=change):
                self.assertFalse(self.client.catalog_matches(payload, CATALOG))

    def test_unconfigured_discovery_entries_do_not_fail_a_complete_import(self):
        self.payload["models"].append({"key": "litellm-free/discovered", "tags": []})
        self.payload["count"] += 1
        self.assertTrue(self.client.catalog_matches(self.payload, CATALOG))
        self.payload["models"].pop(0)
        self.payload["count"] -= 1
        self.assertFalse(self.client.catalog_matches(self.payload, CATALOG))

    def test_local_fallback_and_invalid_output_do_not_report_success(self):
        for response in (self.response(stderr="Gateway is not running. Showing the local cached model catalog."),
                         SimpleNamespace(returncode=0, stdout="invalid", stderr=""), self.response(code=1)):
            with patch.object(self.client.subprocess, "run", return_value=response), patch.object(self.client.time, "sleep"):
                with self.assertRaisesRegex(refresh.RefreshError, "did not confirm"):
                    self.client.update_runtime({}, CATALOG, False)

    def test_timeout_is_bounded_and_does_not_expose_output(self):
        with patch.object(self.client.subprocess, "run", side_effect=subprocess.TimeoutExpired("openclaw", 45)) as run, \
             patch.object(self.client.time, "sleep"):
            with self.assertRaisesRegex(refresh.RefreshError, "did not confirm"):
                self.client.update_runtime({}, CATALOG, True)
            self.assertEqual(run.call_count, 3)

if __name__ == "__main__":
    unittest.main()
