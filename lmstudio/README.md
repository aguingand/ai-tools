# LM Studio config backup

This folder is a mirror of the LM Studio setup on this PC. `sync_lmstudio.py` generates it, so don't edit the copies by hand.

| File | Source |
|------|--------|
| `settings.json` | `~/.lmstudio/settings.json` (app settings) |
| `mcp.json` | `~/.lmstudio/mcp.json` (MCP servers) |
| `http-server-config.json` | local API server settings |
| `presets/` | chat presets, e.g. **Search** |
| `model-load-config/` | per-model load settings (context, GPU offload, MoE-on-CPU, threads) |
| `models.md` / `models.json` | installed models, with the Hugging Face repo to re-download each one |

Secrets are never copied. Any value under a key that looks like a token, key, password or authorization is replaced by `<redacted>`. MCP `env` and `headers` values are redacted unless they are a localhost URL or a number.

## Sync

```powershell
uv run --no-project lmstudio\sync_lmstudio.py            # copy, commit (this folder only), push
uv run --no-project lmstudio\sync_lmstudio.py --dry-run  # copy and show what changed
```

It commits only when something changed, and never touches other uncommitted work in the repo.

## Restore on a new PC

1. Install LM Studio, run it once, then close it.
2. Copy `presets/*` to `~/.lmstudio/config-presets/` and `model-load-config/*` to `~/.lmstudio/.internal/user-concrete-model-default-config/`.
3. Copy `mcp.json` to `~/.lmstudio/mcp.json` and fill in any `<redacted>` values.
4. Re-download the models with the `lms get` commands in `models.md`.
