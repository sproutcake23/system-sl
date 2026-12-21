# Web Search

The **globe** button beside the chat input turns live web search on or off. The
**Search engine** picker in **Settings → General → Web Search** chooses where
those queries go.

## DDGS (built-in)

The default backend is [`ddgs`](https://github.com/deedy5/ddgs), a pure-Python
metasearch library. It needs no key, server or browser, and queries go to
public search engines.

## SearXNG (local)

Choose **SearXNG (local, Docker)** to send queries to a local
[SearXNG](https://searxng.org/) instance over its JSON API instead.

- **Existing instances are used as-is.** The app probes the configured URL
  (default `http://127.0.0.1:8080`, or `SEARXNG_URL` when set and no URL is
  saved). If nothing answers there, it also scans the common local SearXNG
  ports — `127.0.0.1:8080` (Docker Compose) and `127.0.0.1:8888` (manual
  install), also trying `localhost` and `::1` — and adopts the first usable
  JSON instance it finds, saving that address to `searxng_url`. A slow local
  instance is retried with the normal search timeout instead of being
  reported missing, and environment HTTP proxies are bypassed for loopback
  addresses.
- **JSON must be enabled.** SearXNG denies the API by default. Its
  `settings.yml` needs:

  ```yaml
  search:
    formats:
      - html
      - json
  ```

  If an instance is found without that, the app says so and leaves it
  untouched.

- **Managed install.** When nothing is listening and Docker with the Compose
  plugin is available (Linux only), the picker offers to install a managed
  stack under `~/.local/share/system-sl/searxng/` (or `$XDG_DATA_HOME`). The
  compose file and settings template are bundled with the app and pinned to a
  known SearXNG image tag. Installation runs in the background with a
  progress window: writing config, pulling the image, starting the containers,
  then waiting for a JSON health check. Cancelling stops any partial containers
  and removes the newly created files.
- **Background service.** The containers use `restart: always` so they come
  back with Docker at boot, and the app auto-starts an installed managed stack
  in the background on launch when SearXNG is selected. The stack binds
  `127.0.0.1` only.
- **Strict backend.** While SearXNG is selected, DDGS is never contacted. If
  SearXNG is stopped or errors, the search tool returns a clear "unavailable"
  message instead of silently falling back.

Settings are stored in `llm_config.json` as `web_search_backend`
(`"ddgs"` or `"searxng"`) and `searxng_url`.

### Equivalent manual setup

The managed install is equivalent to:

```bash
mkdir -p ~/searxng && cd ~/searxng
curl -fsSLO https://raw.githubusercontent.com/searxng/searxng/master/container/docker-compose.yml \
       https://raw.githubusercontent.com/searxng/searxng/master/container/.env.example
cp .env.example .env
docker compose up -d
```

followed by adding the `json` format to the mounted `settings.yml`. For an
existing instance to be adopted automatically, keep it on
`127.0.0.1:8080` or `127.0.0.1:8888` (or set `SEARXNG_URL`).
