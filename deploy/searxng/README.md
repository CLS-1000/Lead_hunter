# SearXNG for lead_hunter

A private metasearch server on your own machine. It needs no API key and no account, and it's reachable only from localhost.

```bash
cd deploy/searxng
cp settings.example.yml settings.yml          # settings.yml is gitignored: it holds your key
sed -i "s/REPLACE_ME/$(openssl rand -hex 32)/" settings.yml
docker compose up -d
curl -s "http://127.0.0.1:8080/search?q=test&format=json" | head -c 300; echo
```

Then point lead_hunter at it and send a test query:

```bash
cd ../..
uv run run.py --backend searxng --check-search
```

The check prints per-engine health and ends with **OK**, **DEGRADED** or **FAIL**. Only run investigations on OK; DEGRADED means the answering engines ignore quotes and `site:`. Once the check passes, set `search.backend: searxng` in `config/queries.yaml`, or keep passing `--backend searxng`.

Troubleshooting:
- **HTTP 403:** `json` is missing from `search.formats` in `settings.yml`. Add it, then run `docker compose restart`.
- **0 results:** SearXNG's upstream engines (Google, Bing and others) sometimes throttle it. Wait a few minutes, or name engines in `search.searxng.extra_params.engines`.
- **Connection refused:** the container isn't running. `docker compose ps` shows its state.
