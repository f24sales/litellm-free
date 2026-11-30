# Client catalog refresh

`refresh-models.sh` discovers the live `litellm-free` catalog once, validates all
three client configurations, and launches these sibling scripts in parallel:

- `openclaw`: when the injected provider extension advertises a metadata file,
  updates that file atomically and calls the running Gateway's `models.list` with
  the provider ID and `refresh: true`. Checks live model IDs and advertised context
  windows, including removals. An unchanged catalog is verified before scheduling
  another discovery. This works with `gateway.reload.mode` set to `off` and preserves
  `openclaw.json`. Older integrations continue to update configured model rows and
  verify the Gateway's published catalog after its configuration reload.
- `opencode`: updates its catalog, invalidates the running API's configuration
  cache and instances when needed, then checks the loaded catalog.
- `hermes-agent`: updates its catalog and checks Hermes' native provider
  normalization. Hermes rereads the configuration on its next `/model` call.

Each script is also directly executable, for example:

```sh
/opt/safrano9999/litellm-free/ops/openclaw
/opt/safrano9999/litellm-free/ops/opencode
/opt/safrano9999/litellm-free/ops/hermes-agent
```

A standalone invocation discovers the catalog itself and needs only its own
client configuration and service. Run these scripts inside the client container
with its existing provider environment. Keep `refresh_common.py` beside them and
the repository's `llm_model_metadata.py` in the parent directory. Invoke scripts
by their path; do not put this directory ahead of the actual client CLIs in PATH.

On a bare-metal Hermes host, the post-import service can invoke
`python3 ops/hermes-agent --catalog-stdin` directly. Pass the verified provider
snapshot as JSON (`id`, `base_url`, `models`, `metadata`). Set `HERMES_HOME` to
the running Hermes profile and `REFRESH_RUNTIME_DIR` to a writable state directory.
This path uses the existing Hermes provider and needs no OpenClaw installation.

No script restarts a gateway or container. OpenClaw success confirms the running
gateway catalog, not merely a successful configuration write or CLI exit.
Individual status/lock files and the aggregate status are stored under
`REFRESH_RUNTIME_DIR` (default `/var/lib/litellm-free`). Failed client updates
remain pending for a retry; the other client scripts still run.

Hermes verification uses Hermes' own uv-managed Python environment and its native
provider loader. It confirms the catalog even when the messaging gateway is
stopped; this is not a gateway health check. OpenCode receives a limit block only
when both context and output are reported, because its schema rejects partial
limits.

### LLM7

The importer and client refresh read LLM7's public model capabilities for managed
`llm7/` routes. They reuse the last complete snapshot if the catalog is temporarily
unavailable. The public snapshot defaults to `~/.local/state/litellm-free/llm7/capabilities.json`
(`LITELLM_FREE_LLM7_CACHE` overrides it). Hermes receives per-model settings and
a request middleware during refresh. On first install and code updates the refresh
uses Hermes' native plugin activation to notify a running gateway.

The proxy callback reads the same snapshot and filters incompatible function
schemas before dispatch. The Oracle Compose service extends `llm7-policy` from
`deploy/llm7-oracle.compose.yml`. If the proxy already has a LiteLLM config,
keep it and append `llm7_policy.proxy_hook.handler` to its callbacks instead.
