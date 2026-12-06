# SearXNG (local)

A self-hosted [SearXNG](https://github.com/searxng/searxng) metasearch instance for local LLM web search. It is used by the searxng-lite MCP server (`~/code/searxng_lite`) in LM Studio.

- Bound to `127.0.0.1:8888`, so only this PC can reach it.
- JSON output enabled (required by MCP tools), safe search off, rate limiter off.

## Setup

```powershell
copy config\settings.example.yml config\settings.yml
# replace CHANGE_ME with a random key, e.g. the output of: openssl rand -hex 32
docker compose up -d
curl "http://localhost:8888/search?q=test&format=json"
```

`config/settings.yml` is git-ignored because it holds the secret key.

Docker only needs to run while you use web search. `docker compose stop` frees the resources, for example while gaming.

## test-lmstudio-api.ps1

This is an end-to-end check of LM Studio's REST API (`localhost:1234`):

- It measures generation speed of the loaded model.
- It asks a web question through the `mcp/searxng` integration.

It reads the API token from the `LM_API_TOKEN` user environment variable (`setx LM_API_TOKEN "..."`) and never prints it.

```powershell
powershell -ExecutionPolicy Bypass -File searxng\test-lmstudio-api.ps1
```
