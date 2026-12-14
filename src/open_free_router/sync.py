"""Sync registry models to agent config files (Pi, OMP, OpenCode, Hermes).

Usage:
    open-free-router sync                  # sync all agents
    open-free-router sync --agent omp      # sync only OMP
    open-free-router sync --agent opencode # sync only OpenCode
    open-free-router sync --agent hermes    # sync only Hermes
    open-free-router sync --diff           # show diff, don't write
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import date
from pathlib import Path

from open_free_router.registry import Registry

# Placeholder API key for all agent config syncs. The local proxy at
# 127.0.0.1:8337 does NOT validate incoming credentials (it authenticates
# to each upstream itself from the registry), so any non-empty value
# satisfies the agent's "is this provider configured?" check without
# exposing real upstream keys outside the registry.
PROXY_PLACEHOLDER_KEY = "open-free-router"


# ── Paths ──
OMP_MODELS = Path.home() / ".omp" / "agent" / "models.yml"
OMP_CONFIG = Path.home() / ".omp" / "agent" / "config.yml"
OPENCODE_CONFIG = Path.home() / ".config" / "opencode" / "opencode.jsonc"
HERMES_CONFIG = Path.home() / ".hermes" / "config.yaml"
PI_MODELS_PATH = Path.home() / ".pi" / "agent" / "models.json"
BACKUP_DIR = Path.home() / ".openclaw" / "agent-backup" / date.today().isoformat()


def write_pi_models(reg: Registry, do_write: bool = True, proxy_url: str = "http://127.0.0.1:8337/v1") -> list[str]:
    """Write registry models to Pi's models.json if Pi config dir exists.

    Pi expects {providers: {name: {baseUrl, models: [...]}}}
    All providers point to the local single-port proxy; routing is by model ID.
    Model IDs are prefixed with provider name (e.g. nv/glm-5.2)
    so users can distinguish which upstream provides the model.

    Merge semantics (same contract as sync_omp / sync_opencode):
    reads the existing file first and keeps every provider that does NOT
    point at the local proxy, then replaces the local-proxy entries with
    fresh ones from the registry. Hand-configured providers (e.g. an
    Anthropic-compatible mirror set up by hand in models.json) survive
    every sync and every daemon restart.
    Returns list of provider names written.
    """
    if not PI_MODELS_PATH.parent.exists():
        return []
    try:
        from open_free_router.config import _PI_PROVIDER_NAMES

        local_proxy_markers = ("127.0.0.1", "localhost")

        # Keep every non-local-proxy provider the user configured by hand.
        existing: dict = {}
        if PI_MODELS_PATH.exists():
            try:
                existing = json.loads(PI_MODELS_PATH.read_text()).get("providers", {})
                if not isinstance(existing, dict):
                    existing = {}
            except Exception:
                existing = {}
        providers = {
            pname: block
            for pname, block in existing.items()
            if not any(m in str(block.get("baseUrl", "")) for m in local_proxy_markers)
        }
        removed = [p for p in existing if p not in providers]
        if removed:
            print(f"  Preserved {len(providers)} hand-configured Pi providers: {', '.join(providers)}")

        for name, p in reg.providers.items():
            pi_name = _PI_PROVIDER_NAMES.get(name, name)
            providers[pi_name] = {
                "baseUrl": proxy_url,
                # Pi only lists a provider's models as "available" when the
                # provider is "configured" — i.e. checkAuth(provider) is
                # non-undefined (provider-composer.js configuredApiKey():
                # extension?.apiKey ?? config?.apiKey). auth.json holds only
                # the real upstream keys; without a per-provider apiKey in
                # models.json, Pi hides all our injected providers behind
                # "Only showing models from configured providers."
                # The local proxy does NOT validate incoming credentials
                # (it authenticates to each upstream itself from the
                # registry), so a single non-empty placeholder satisfies
                # Pi's "is this provider configured" gate for every channel.
                "apiKey": PROXY_PLACEHOLDER_KEY,
                "models": [
                    {
                        "id": f"{p.model_prefix}/{m.id}",
                        "name": m.name or m.id,
                        "contextWindow": m.context_window,
                        "maxTokens": m.max_tokens,
                        "reasoning": m.reasoning,
                        # Pi requires an explicit api for each model. Every
                        # instance points at the local single-port proxy,
                        # which is OpenAI-compatible, so they all use the
                        # same value. mirrors the "api" field Pi itself
                        # writes into models-store.json for these providers.
                        "api": "openai-completions",
                    }
                    for m in p.models
                ],
            }
        if do_write:
            PI_MODELS_PATH.parent.mkdir(parents=True, exist_ok=True)
            PI_MODELS_PATH.write_text(json.dumps({"providers": providers}, indent=2, ensure_ascii=False) + "\n")
        total = sum(len(p["models"]) for p in providers.values())
        print(f"  ✓ wrote {total} models to Pi ({PI_MODELS_PATH})")
        return list(providers.keys())
    except Exception as e:
        print(f"  ⚠ failed to write Pi models: {e}")
        return []


def _backup():
    """Backup agent config files before overwriting."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    for f in [OMP_MODELS, OMP_CONFIG, OPENCODE_CONFIG, HERMES_CONFIG, PI_MODELS_PATH]:
        if f.exists():
            shutil.copy2(str(f), str(BACKUP_DIR / f.name))


# ══════════════════════════════════════
# OMP sync
# ══════════════════════════════════════
def sync_omp(reg: Registry, do_write: bool = True, proxy_url: str = "http://127.0.0.1:8337/v1") -> list[str]:
    """Sync registry → OMP models.yml.

    First removes ALL providers that point to the local proxy, then writes
    fresh entries from the registry. Prevents stale duplicates.

    Uses ruamel.yaml's round-trip mode (not regex text surgery) so any
    provider blocks the user configured by hand — comments, formatting,
    unrelated entries — survive untouched. A previous regex-based
    implementation matched "2-space indent, colon at end" to find provider
    blocks; that breaks on anything the regex didn't anticipate (tabs,
    multi-line values, differently-indented comments), silently mangling
    or losing hand-edited config on the same pass that's supposed to only
    touch open-free-router's own entries.
    """
    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)

    if OMP_MODELS.exists():
        with open(OMP_MODELS) as f:
            doc = None
            try:
                doc = yaml.load(f)
            except Exception as e:
                # The existing file is malformed YAML (e.g. an unquoted
                # model name containing a colon from an older regex-based
                # sync). Re-parse is impossible, so start from a clean
                # document rather than aborting the whole sync — the fresh
                # write below replaces the broken file. Hand-configured
                # entries in an unparseable file are already unrecoverable;
                # _backup() already has a copy.
                print(f"  ⚠ {OMP_MODELS} unparseable ({e}); rewriting from scratch")
                doc = None
    else:
        doc = None
    if not isinstance(doc, CommentedMap):
        doc = CommentedMap()
    if not isinstance(doc.get("providers"), CommentedMap):
        doc["providers"] = CommentedMap()
    providers = doc["providers"]

    local_proxy_markers = ("127.0.0.1", "localhost")

    def _points_to_local_proxy(block) -> bool:
        if not isinstance(block, dict):
            return False
        return any(marker in str(block.get("baseUrl", "")) for marker in local_proxy_markers)

    # Remove ALL provider blocks pointing to the local proxy (including
    # ones for providers no longer in the registry) so stale entries can't
    # accumulate; unrelated hand-configured providers are left alone.
    removed = [pname for pname in list(providers.keys()) if _points_to_local_proxy(providers[pname])]
    for pname in removed:
        del providers[pname]

    changes = []
    for name, p in reg.providers.items():
        block = CommentedMap()
        block["baseUrl"] = proxy_url
        block["apiKey"] = PROXY_PLACEHOLDER_KEY
        block["api"] = "openai-completions"
        model_blocks = CommentedSeq()
        for m in p.models:
            mblock = CommentedMap()
            mblock["id"] = m.id
            mblock["name"] = m.name or m.id
            mblock["reasoning"] = bool(m.reasoning)
            mblock["input"] = ["text"]
            mblock["contextWindow"] = m.context_window
            mblock["maxTokens"] = m.max_tokens
            mblock["cost"] = CommentedMap(
                [("input", 0), ("output", 0), ("cacheRead", 0), ("cacheWrite", 0)]
            )
            model_blocks.append(mblock)
        block["models"] = model_blocks
        providers[name] = block
        changes.append(name)

    if removed:
        print(f"  Removed {len(removed)} stale OMP providers: {', '.join(removed)}")

    if do_write:
        OMP_MODELS.parent.mkdir(parents=True, exist_ok=True)
        with open(OMP_MODELS, "w") as f:
            yaml.dump(doc, f)
    return changes


# ══════════════════════════════════════
# OpenCode sync
# ══════════════════════════════════════
def sync_opencode(reg: Registry, do_write: bool = True, proxy_url: str = "http://127.0.0.1:8337/v1") -> list[str]:
    """Sync registry → OpenCode opencode.json.

    First removes ALL providers that point to the local proxy (baseURL
    contains 127.0.0.1 or localhost), then writes fresh entries from the
    registry. This prevents duplicate local-* / provider-* entries from
    accumulating across syncs.
    """
    if OPENCODE_CONFIG.exists():
        raw_text = OPENCODE_CONFIG.read_text()
        data = None
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            text = re.sub(r'//[^\n]*', '', raw_text)
            text = re.sub(r',\s*([}\])]', r'\1', text, re.DOTALL)
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                decoder = json.JSONDecoder()
                try:
                    data, _ = decoder.raw_decode(raw_text.lstrip())
                except json.JSONDecodeError:
                    data = {"provider": {}}
    else:
        data = {"provider": {}}

    if "provider" not in data:
        data["provider"] = {}

    # Remove all providers pointing to local proxy (stale duplicates)
    local_proxy_markers = ("127.0.0.1", "localhost")
    removed = []
    for pname in list(data["provider"]):
        opts = data["provider"][pname].get("options", {})
        base_url = opts.get("baseURL", "")
        if any(marker in base_url for marker in local_proxy_markers):
            del data["provider"][pname]
            removed.append(pname)

    # Write fresh entries from registry
    changes = []
    for name, p in reg.providers.items():
        models_map = {}
        for m in p.models:
            mkey = m.id.split("/")[-1].replace(":free", "")
            models_map[mkey] = {
                "name": m.name or m.id,
                "id": m.id,
                "reasoning": m.reasoning,
                "limit": {
                    "context": m.context_window,
                    "output": m.max_tokens,
                },
            }
        data["provider"][name] = {
            "name": name.replace("-", " ").title(),
            "npm": "@ai-sdk/openai-compatible",
            "models": models_map,
            "options": {"baseURL": proxy_url, "apiKey": PROXY_PLACEHOLDER_KEY},
        }
        changes.append(name)

    # Aggregate endpoint: the router itself as a named provider, so the local
    # proxy is selectable as "open-free-router/<model>" instead of only
    # through the per-upstream provider names (nvidia-nim, openrouter, ...).
    # Lists the full catalog: every registry model (wire id
    # prefix/model-id, exactly what the proxy expects) plus the tier trio
    # (tier/high|mid|low), whose ids are computed at runtime by tiers.py
    # (TIER_IDS) and never appear in the registry.
    # Model keys sanitize the '/' in the wire id so the provider/key pair
    # stays unambiguous for opencode's model references; the id field
    # carries the real id sent to the proxy.
    aggregate_models: dict = {
        "tier-high": {
            "name": "tier/high — auto best free model",
            "id": "tier/high",
            "reasoning": False,
            "limit": {"context": 262144, "output": 16384},
        },
        "tier-mid": {
            "name": "tier/mid — auto mid free model",
            "id": "tier/mid",
            "reasoning": False,
            "limit": {"context": 262144, "output": 16384},
        },
        "tier-low": {
            "name": "tier/low — auto cheap free model",
            "id": "tier/low",
            "reasoning": False,
            "limit": {"context": 262144, "output": 16384},
        },
    }
    for name, p in reg.providers.items():
        for m in p.models:
            wire_id = f"{p.model_prefix}/{m.id}" if p.model_prefix else m.id
            aggregate_models[wire_id.replace("/", "-")] = {
                "name": wire_id,
                "id": wire_id,
                "reasoning": bool(m.reasoning),
                "limit": {"context": m.context_window, "output": m.max_tokens},
            }
    data["provider"]["open-free-router"] = {
        "name": "Open Free Router (local)",
        "npm": "@ai-sdk/openai-compatible",
        "models": aggregate_models,
        "options": {"baseURL": proxy_url, "apiKey": PROXY_PLACEHOLDER_KEY},
    }

    if removed:
        print(f"  Removed {len(removed)} stale local-proxy providers: {', '.join(removed)}")

    if do_write:
        OPENCODE_CONFIG.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return changes


# ══════════════════════════════════════
# Hermes sync
# ══════════════════════════════════════
def sync_hermes(reg: Registry, do_write: bool = True, proxy_url: str = "http://127.0.0.1:8337/v1") -> list[str]:
    """Ensure Hermes has a custom_providers entry pointing to the proxy.

    Hermes auto-discovers models from the /v1/models endpoint at runtime,
    so we don't need to write a static model list. We only need to ensure
    a custom_providers entry exists with the correct base_url.
    """
    if not HERMES_CONFIG.exists():
        return []

    import yaml

    try:
        text = HERMES_CONFIG.read_text()
        config = yaml.safe_load(text) or {}
    except Exception:
        return []

    if not isinstance(config, dict):
        return []

    custom_providers = config.get("custom_providers", [])
    if not isinstance(custom_providers, list):
        custom_providers = []

    changes = []
    existing_names = {cp.get("name") for cp in custom_providers if isinstance(cp, dict)}

    # Check if we already have an entry pointing to our proxy
    has_entry = any(
        cp.get("base_url", "").rstrip("/") == proxy_url.rstrip("/")
        for cp in custom_providers
        if isinstance(cp, dict)
    )

    if not has_entry:
        new_entry = {
            "name": "open-free-router",
            "api_mode": "chat_completions",
            "base_url": proxy_url,
            "api_key": PROXY_PLACEHOLDER_KEY,
            "model": "glm-5.2",  # default model
            "context_length": 262144,
            "max_tokens": 16384,
            "discover_models": True,  # Hermes will auto-discover from /v1/models
        }
        custom_providers.append(new_entry)
        config["custom_providers"] = custom_providers
        changes.append("open-free-router")

    if do_write and changes:
        try:
            # Write back preserving YAML format
            new_text = yaml.dump(config, default_flow_style=False, allow_unicode=True, sort_keys=False)
            HERMES_CONFIG.write_text(new_text)
        except Exception:
            pass

    return changes


# ══════════════════════════════════════
# Main
# ══════════════════════════════════════
def sync_all(reg: Registry, do_write: bool = True, agents: list[str] | None = None, proxy_url: str = "http://127.0.0.1:8337/v1") -> dict[str, list[str]]:
    """Sync registry to all agents. Returns {agent: [changed_providers]}."""
    if agents is None:
        agents = ["pi", "omp", "opencode", "hermes"]

    if do_write:
        _backup()

    results = {}
    sync_map = {
        "pi": write_pi_models,
        "omp": sync_omp,
        "opencode": sync_opencode,
        "hermes": sync_hermes,
    }

    for agent in agents:
        fn = sync_map.get(agent)
        if fn:
            try:
                changes = fn(reg, do_write=do_write, proxy_url=proxy_url)
                results[agent] = changes
            except Exception as e:
                results[agent] = [f"ERROR: {e}"]

    return results
