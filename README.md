# Meta, Instagram, Facebook Ads MCP

<p align="center">
  <img src="docs/assets/armavita-meta-ads-mcp-hero-1080.jpg" alt="ArmaVita Meta Ads MCP hero image" width="100%" />
</p>

<p align="center"><strong>Brought to you by <a href="https://armavita.com">ArmaVita.com</a></strong></p>
<p align="center">Need a custom implementation? <a href="https://armavita.com">Contact us</a>.</p>

`armavita-meta-ads-mcp` is a local Model Context Protocol server for Meta Ads.
It is built for local MCP clients (Claude Code, Cursor, Codex) and supports:

- Meta access token auth (`META_ACCESS_TOKEN`)
- Local OAuth flow (`META_APP_ID` + `META_APP_SECRET`)
- stdio MCP transport only
- Python `3.11+`
- `mcp[cli]==1.27.2`
- Meta Marketing API `v25.0` by default (`META_GRAPH_API_VERSION` override supported)

Current contract version: `2.1.1` (**78 tools**). `armavita-meta-ads-mcp --version` also prints the git commit it was installed from.

The default OAuth scope (`META_AUTH_SCOPE`) requests `ads_management`, `ads_read`, `business_management`, `public_profile`, `pages_show_list` and `pages_read_engagement`. (`instagram_basic` and `threads_business_basic` were dropped in ADS-83: Facebook refuses them for this kind of login.) The catalog tools additionally require `catalog_management` — add it to `META_AUTH_SCOPE` if you use them.

## Install

From PyPI (once published):

```bash
pip install armavita-meta-ads-mcp
```

From GitHub with uv (how this fork is installed and updated):

```bash
# Linux / WSL / macOS. uv fetches Python 3.12 itself if it is missing.
curl -LsSf https://astral.sh/uv/install.sh | sh   # once, if `uv --version` fails
uv tool install --force --python 3.12 "git+https://github.com/maloriedelilah/armavita-meta-ads-mcp@main"
which armavita-meta-ads-mcp                         # e.g. ~/.local/bin/armavita-meta-ads-mcp
# Prints nothing? ~/.local/bin isn't on PATH yet (common on fresh WSL):
# run `uv tool update-shell` and open a new terminal, or use the full path.

# After a PR merges, pull the new main:
uv tool install --force --reinstall --python 3.12 "git+https://github.com/maloriedelilah/armavita-meta-ads-mcp@main"
```

```powershell
# Windows: uv works the same way (install uv from https://docs.astral.sh/uv/)
uv tool install --force --python 3.12 "git+https://github.com/maloriedelilah/armavita-meta-ads-mcp@main"

# Or with the Python launcher. Don't add --no-deps: it skips mcp, httpx,
# Pillow and requests, so a fresh install fails on import and a dependency
# bump on main breaks silently.
py -3.12 -m pip install --user --force-reinstall "git+https://github.com/maloriedelilah/armavita-meta-ads-mcp@main"
```

`@main` installs whatever is on main at that moment. To know exactly which version a machine runs, install a commit instead (`...armavita-meta-ads-mcp@<sha>`).

Two Linux traps:

- `py` on Linux is usually an unrelated tool (`pythonpy`), not the Windows Python launcher, so the Windows command fails with `unrecognized arguments: -m pip install`.
- `pip install --user` on Debian/Ubuntu (including WSL) is refused with `externally-managed-environment` (PEP 668). `uv tool install` gives the server its own environment instead.

From source (recommended during development):

```bash
uv sync
```

## Run

```bash
armavita-meta-ads-mcp
```

Module entrypoint:

```bash
python -m armavita_meta_ads_mcp
```

Login flow:

```bash
armavita-meta-ads-mcp --login
```

Remote (HTTP) connector, for clients that can't start a local process. It needs a shared secret and a tunnel; see the [HTTP mode guide](docs/http-mode.md):

```bash
ARMAVITA_MCP_SHARED_SECRET="$(cat ~/.config/armavita-meta-ads-mcp/http-secret)" \
  armavita-meta-ads-mcp --transport streamable-http --host 127.0.0.1 --port 8765 --allowed-host mcp.example.com
```

## Quick MCP Client Config

Minimal MCP server registration (JSON format used by many clients):

```json
{
  "mcpServers": {
    "meta-ads-armavita": {
      "command": "armavita-meta-ads-mcp",
      "env": {
        "META_ACCESS_TOKEN": "EA...",
        "META_GRAPH_API_VERSION": "v25.0"
      }
    }
  }
}
```

The token comes only from the server's side: `META_ACCESS_TOKEN` here, the `--login` cache, or (in HTTP mode) the request's `Authorization` header. No tool takes it as an argument, so it never passes through the conversation; a `meta_access_token` argument is refused.

OAuth mode (no direct token in config):

```json
{
  "mcpServers": {
    "meta-ads-armavita": {
      "command": "armavita-meta-ads-mcp",
      "env": {
        "META_APP_ID": "YOUR_APP_ID",
        "META_APP_SECRET": "YOUR_APP_SECRET"
      }
    }
  }
}
```

Then run once to complete login:

```bash
armavita-meta-ads-mcp --login
```

### Claude desktop app on Linux / WSL

The app's **Edit config** link can't open an editor from inside WSL, so edit the file by hand:

```bash
mkdir -p ~/.config/Claude
nano ~/.config/Claude/claude_desktop_config.json
```

- Use the full path from `which armavita-meta-ads-mcp` as `command`. The app doesn't read your shell's `PATH`.
- If the file already exists (for example with a `preferences` block), keep everything in it and add `mcpServers` as another top-level key.
- Put the token into `env` yourself, directly in the file. The file then holds a long-lived Meta token in plain text: make it readable only by you (`chmod 600 ~/.config/Claude/claude_desktop_config.json`) and never paste its contents anywhere.
- Check the JSON, then fully quit and reopen the app (closing the window is not enough):

```bash
python3 -m json.tool ~/.config/Claude/claude_desktop_config.json > /dev/null && echo OK
```

The server then shows as **Running** under the app's developer settings.

## Advanced Environment Variables

Beyond the core auth variables above, the server reads five optional knobs:

| Variable | Default | Effect |
| --- | --- | --- |
| `META_LOGIN_CONFIG_ID` | unset | Facebook Login for Business configuration ID appended to the OAuth authorization URL. |
| `META_ADS_DISABLE_CALLBACK_SERVER` | unset | Set to any value to disable the local OAuth callback server (token/OAuth login flows will error instead of opening a port). |
| `META_MCP_DR_CAMPAIGN_SCAN_LIMIT` | `10` | Number of ad accounts whose campaigns are scanned by `search_web_content` research queries. |
| `META_MCP_DISABLE_DELIVERY_FALLBACK` | `1` | Set to `0` to let `estimate_audience_size` fall back to the `delivery_estimate` edge when `reachestimate` returns an error. |
| `META_MEDIA_ROOT` | unset | Local installs only: the one folder `upload_ad_image_asset` and `upload_ad_video_asset` may read files from, given as paths relative to it. Absolute paths, `..` and links leading out are refused. Unset means no local files; send images as base64. Never read in HTTP mode. |

## Tool Coverage (78 tools)

### Accounts & controls
- `list_ad_accounts`, `read_ad_account`, `get_account_controls`, `update_account_controls`, `list_account_pages`, `search_pages`

### Campaigns
- `list_campaigns`, `read_campaign`, `create_campaign`, `update_campaign`, `create_campaign_budget_schedule`

### Ad sets
- `list_ad_sets`, `read_ad_set`, `create_ad_set`, `update_ad_set`

### Ads, creatives & media
- `list_ads`, `read_ad`, `create_ad`, `update_ad`, `list_ad_previews`
- `list_ad_creatives`, `read_ad_creative`, `create_ad_creative`, `update_ad_creative`
- `upload_ad_image_asset`, `upload_ad_video_asset`, `read_ad_image`, `export_ad_image_file`
- `list_ad_images`, `list_ad_videos`

### Insights & reporting
- `list_insights`, `create_report`
- Async insights: `create_insights_job`, `read_insights_job`, `read_insights_job_results`
- `list_ad_custom_derived_metrics`

### Value rules
- `list_value_rule_sets`, `read_value_rule_set` (with each rule's name, `adjust_sign`, `adjust_value` and status; Meta does not return the condition a rule matches, such as age or gender)
- Attach with `value_rule_set_id` on `create_ad_set` / `update_ad_set`; detach on update with `value_rule_set_id: ""` plus `send_empty: ["value_rule_set_id"]` (an empty value alone changes nothing); `read_ad_set` and `list_ad_sets` return it

### Custom conversions
- `list_custom_conversions`, `read_custom_conversion`, `create_custom_conversion`, `update_custom_conversion`

### Targeting research
- `search_interests`, `suggest_interests`, `estimate_audience_size`, `search_behaviors`, `search_demographics`, `search_geo_locations`

### Audiences
- `list_custom_audiences`, `read_custom_audience`, `create_custom_audience`, `update_custom_audience`
- `create_lookalike_audience`, `manage_custom_audience_users`

### Catalogs & products
- `list_product_catalogs`, `list_product_sets`, `list_products`, `upsert_product`, `batch_products`

### Duplication
- `clone_campaign`, `clone_ad_set`, `clone_ad`, `clone_ad_creative` (refuses: Meta has no copy call for creatives; use `create_ad_creative`)

### Ads Library & research helpers
- `search_ads_archive`
- `search_web_content`, `read_web_content`

### Conversions API (CAPI)
- `send_capi_events`, `list_business_datasets`, `read_dataset_quality`

### Partnership & branded content
- `list_branded_content_ad_permissions`, `grant_branded_content_ad_permission`

### Reach & frequency
- `list_reach_frequency_predictions`, `create_reach_frequency_prediction`, `read_reach_frequency_prediction`

### Recommendations
- `list_recommendations`, `apply_recommendation`

### Threads
- `create_threads_account`, `get_threads_account`

## Pagination

Cursor-based pagination is supported on list/read streams that expose `page_cursor`:

- Accounts: `list_ad_accounts`
- Campaigns: `list_campaigns`
- Ad sets: `list_ad_sets`
- Ads: `list_ads`, `list_ad_creatives`
- Media library: `list_ad_images`, `list_ad_videos`
- Insights: `list_insights`, `read_insights_job_results`
- Targeting: `search_interests`, `suggest_interests`, `search_behaviors`, `search_demographics`, `search_geo_locations`
- Audiences: `list_custom_audiences`
- Custom conversions: `list_custom_conversions`
- Catalogs: `list_product_catalogs`, `list_product_sets`, `list_products`
- Derived metrics: `list_ad_custom_derived_metrics`
- Partnership: `list_branded_content_ad_permissions`
- Reach & frequency: `list_reach_frequency_predictions`
- CAPI datasets: `list_business_datasets`
- Ads Library: `search_ads_archive`

Use `page_cursor` with the `paging.cursors.after` value from the previous response.
Responses preserve Meta's native `paging` object.

## Insights Query Notes

- `list_insights` accepts an optional `fields` parameter (defaults to a standard KPI set). A name may have only letters, digits and `_`: Meta refuses one with a space, so a custom metric called "My ROAS" can't be asked for by name.
- `list_insights` and `create_report` support either:
  - `date_range` as `{ "since": "YYYY-MM-DD", "until": "YYYY-MM-DD" }`, or
  - `date_range` as a preset (for example `last_30d`, `maximum`).
- `create_report.comparison_period` uses the same format and validation as `date_range`.
- `list_insights`, `create_report`, and async insights accept `action_attribution_windows`. Deprecated windows (`7d_view`, `28d_view`) return warnings and may yield empty data under v25.
- `previous_30d` is normalized to `last_30d`.
- For action metrics, use `action_breakdowns` (and optional `summary_action_breakdowns`) instead of mixing action keys into `breakdowns`.

### Async insights workflow (including MMM CSV)

1. `create_insights_job(object_id, breakdowns=["mmm"], export_format="csv", ...)` → `report_run_id`
2. Poll `read_insights_job(report_run_id)` until `async_status` is `Job Completed` (also returns `async_percent_completion` and `async_report_url` when available)
3. Fetch rows via `read_insights_job_results(report_run_id)` or download `async_report_url`

## v25 behavior notes

- **API version:** default `v25.0` — the current latest Marketing/Graph API version (released Feb 18, 2026). Set `META_GRAPH_API_VERSION` to override. Watch the Meta changelog before adopting a future version as the default.
- **Campaign budgets:** `create_campaign` no longer silently applies `daily_budget=1000`. Provide `daily_budget`/`lifetime_budget`, set `use_ad_set_level_budgets=True`, or pass `apply_default_budget=True` to opt in to the MCP default.
- **Special ad categories:** when `special_ad_categories` includes HOUSING, EMPLOYMENT, or FINANCIAL_PRODUCTS_SERVICES, `special_ad_category_country` is required on create/update.
- **Ad set placement opt-out:** `placement_soft_opt_out` must be an object keyed by placement group, for example:
  ```json
  {
    "facebook_positions": ["marketplace"],
    "instagram_positions": ["stream"]
  }
  ```
  Allowed keys: `facebook_positions`, `instagram_positions`, `audience_network_positions`, `messenger_positions`, `threads_positions`.
- **Advantage+ duplication/create guard:** deprecated Advantage+ Shopping/App campaign signatures are blocked on `create_campaign` (when `smart_promotion_type` is set) and on `clone_campaign` / `clone_ad_set` / `clone_ad` preflight. Use `migrate_to_advantage_plus` on `update_campaign` / `clone_campaign` where supported.
- **Carousel & catalog creatives:** `create_ad_creative` supports `carousel_cards`, `product_set_id` (see `list_product_sets`), and `url_tags`. `create_ad` supports `conversion_domain`.
- **Video upload:** `upload_ad_video_asset` accepts `video_source_url` or local `video_file_path` (multipart).
- **Ads Library:** `search_ads_archive` exposes v25 filters including `ad_active_status`, delivery date bounds, `search_page_ids`, `search_type`, `languages`, `media_type`, and `publisher_platforms`.

## Security

- Access tokens are redacted from URL fields returned by the server (including nested `paging.next` URLs).
- The Meta token is sent to Graph only in the `Authorization: Bearer` header, never in a URL or form body.
- Logs pass through a filter that removes tokens and the HTTP shared secret.
- In HTTP mode:
  - every request needs the `X-Armavita-Key` shared secret, checked in constant time;
  - the Meta token comes only from that request's own header;
  - request bodies are capped at 44 MiB;
  - the host's files and network are never exposed to callers.
  See [docs/http-mode.md](docs/http-mode.md).

## Docs

- [Authentication Setup Guide](docs/auth-setup.md)
- [Local Client Guide](docs/local-client-guide.md)
- [HTTP Mode (remote connector) Guide](docs/http-mode.md)
- [Security Policy](SECURITY.md)

## Scope

- This repository is an OSS local MCP server.
- Transport mode is local `stdio` only.
- Tool aliases are intentionally not exposed.

## License

GNU Affero General Public License v3.0 (AGPLv3). See `LICENSE`.
