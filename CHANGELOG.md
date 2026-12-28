# Changelog

## Unreleased

### Security

- **No tool lets a caller's `fields` reach people's comments or tokens (ADS-336, found by Errata).**
  - `read_custom_conversion`, `read_value_rule_set` and `read_reach_frequency_prediction` sent any `fields` for any id. With a Page post's id, `comments{from,message}` asked for its comments, names included, around the comment switch and screen.
  - Every tool's `fields` now goes through one check: simple names only (no braces or dots), and none that returns a credential or other people's personal data. That covers the list and insights tools and the ads archive too.
  - Those three tools also send only the fields they know, whatever the id.
  - A caller's own dict (a prediction, a product, a branded content permission) can no longer carry `method`, `ids`, `batch` or an unchecked `fields`, which Graph reads as instructions.
- **Follow-ups from the reviews of ADS-331 and ADS-336 (ADS-337).**
  - A plan to hide or answer a comment is refused if its picture was swapped since, not only if its words changed.
  - `read_ad_comments` says when a comment has something attached (`has_attachment`).
  - `fields` can end in a comma. Meta refuses "spend,clicks,", so the empty name is dropped first.
  - An Instagram comment's `text`, `username` and `user` are refused as fields too, and `ids[0]` counts as `ids` in a write.
- **The image builds with a locked, hash-checked build backend (ADS-233, Errata's L1 on ADS-230).**
  - Building the project used to fetch `hatchling` from PyPI, unpinned and unhashed, through build isolation.
  - Now `hatchling==1.33.0` is pinned in `build-system.requires` and in a non-default `build` dependency group, and locked in `uv.lock` with its dependencies.
  - The Dockerfile installs that group with `--require-hashes`, then builds with `--no-build-isolation`.
  - Runtime dependencies are unchanged.

## 2.1.1 — 2026-11-23

### Security

- **Dependencies refreshed (ADS-229, Errata's weekly review).** The image installs exactly `uv.lock`. The lock was months behind: pip-audit found 159 advisories in 15 packages, and none now.
  - `mcp[cli]` was hard-pinned at 1.27.2. It's now `>=1.30,<2`, which locks 1.30.0.
  - Notable moves:
    - Pillow 12.1.1 → 13.0.0, fixing GIF, APNG and EXIF decoder DoS reachable through `open_image`;
    - starlette 0.52.1 → 1.10.0;
    - python-multipart 0.0.22 → 0.0.34;
    - PyJWT 2.11.0 → 2.15.1;
    - cryptography 46.0.5 → 50.0.2;
    - urllib3 2.6.3 → 2.8.0;
    - requests 2.32.5 → 2.34.2;
    - uvicorn 0.41.0 → 0.54.0.
  - No tool behaviour changes.

### Changed

- **The `--login` browser pages say what happened in plain words (ADS-220, standards:page-text).**
  - Success is "Connected to Meta", and says how long the token lasts.
  - A failure is "Not connected", with the reason and the command to run again.
  - A stray reply is "Nothing changed".
  - Jargon ("a CSRF check") and error codes no longer appear on the page. The terminal still prints the error code.
- **The `--login` success page says how long the token really lasts (ADS-228).** It used to say "about 60 days" even when Facebook wouldn't extend the token and only the short-lived one (an hour or two) was stored. Now it reads the lifetime from the exchange: "about N days" for an extended token, or "Facebook didn't extend this token, so it lasts only about 2 hours. Run armavita-meta-ads-mcp --login again…" for a short one.

## 2.1.0 — 2026-11-20

### Changed

- **`create_ad_creative` refuses `self_ai_disclosure: "OPT_IN"` (ADS-213).**
  - **Why:** Meta accepts it through the API with no error, then drops it. On Nov 20, three OPT_IN test creatives (two from this server's tools, one from Graph Explorer straight to Graph) all showed Ads Manager's AI box off. A creative made through Meta's own connector showed it on.
  - **What happens now:** the call is refused before anything reaches Meta. The reply points to Meta's own connector, or to having the author tick the AI box on the ad in Ads Manager.
  - `"OPT_OUT"` is still accepted and sent, but it changes nothing.
- **`read_ad_creative` no longer returns `self_ai_disclosure` or `self_ai_disclosure_read`, and no longer asks Graph for the field.**
  - **Why:** it reads back blank for every creative, whatever was sent and whichever tool made it. A blank was misread as "off", or as a declaration that failed.
  - **What replaces them:** an `ai_disclosure_note` that says this in plain words.
- `update_ad_creative`'s description now says the same.

## 2.0.0 — 2026-11-17

The first version number since 1.2.0 (July): everything below shipped on main between then and now, so `1.2.0` no longer told anyone what was installed. A major bump because tools were removed and empty values changed meaning. `--version` now also prints the git commit the package was installed from (ADS-207).

### Changed

- **Empty values mean "not given" (ADS-61, ADS-96).** Some clients fill every unused field with `""`, `[]` or `{}`, and Graph took those as real values: a budget edit could also clear frequency caps, the attribution window, bid constraints or the value rule set. Now an empty value in an optional argument is dropped, on every tool.
- **`send_empty` is the one way to clear a field.** Send the field empty and name it, e.g. `frequency_control_specs: [], send_empty: ["frequency_control_specs"]`. Each update tool lists what it can clear: `update_ad_set` (attribution_spec, bid_constraints, end_time, frequency_control_specs, value_rule_set_id), `update_campaign` (bid_constraints, special_ad_categories), `update_ad` (tracking_specs), `update_custom_audience` and `update_custom_conversion` (description). A name the tool can't clear, or one sent with a non-empty value, is refused before anything reaches Meta; the reply's `sent_empty` lists what was cleared.
- **Detaching a value rule set** is now `value_rule_set_id: ""` with `send_empty: ["value_rule_set_id"]`. An empty string on its own keeps the current set (it used to detach it).
- **Removing an ad set's end date** is `end_time: ""` with `send_empty: ["end_time"]` (sent to Graph as `end_time=0`). It needs a daily budget on the ad set or its campaign.

### Removed

- `delete_custom_audience` and `delete_custom_conversion` (ADS-54). This server never deletes anything; the account owner deletes in Ads Manager.

### Added

- **HTTP mode guard (ADS-46, security).**
  - Every request needs an `X-Armavita-Key` header matching `ARMAVITA_MCP_SHARED_SECRET`. The comparison is constant-time over SHA-256 digests, and a mismatch gets a 401 before the MCP SDK sees the request.
  - The server refuses to start in HTTP mode without a secret of at least 32 characters. `--no-shared-secret` is for local tests only: it's refused on a non-loopback host or with `--allowed-host`.
  - Request bodies are capped at 44 MiB (the largest image upload plus JSON). The cap is checked against Content-Length and while a chunked body streams in, and either way the reply is a 413.
  - The shared secret is redacted from logs, both by header name and as its exact value.
  - The secret may contain only letters, digits, `-` and `_` (what `secrets.token_urlsafe` produces), so it can't appear escaped in a repr where literal redaction would miss it.
  - A body must arrive within 120 seconds (otherwise 408), and all requests together hold at most about 96 MiB of body (otherwise 503).
  - Logs: rich's `RichHandler`, which the MCP SDK installs on the root logger, is replaced with a plain stderr handler. The redacting filter also drops the live exception after rendering a redacted traceback. A rich traceback used to print secrets and tokens from the exception (and its locals) in the clear.
  - New guide, [docs/http-mode.md](docs/http-mode.md): the start command, Cloudflare Tunnel versus Claude MCP tunnels, connector headers and rotation.
- Streamable HTTP transport (`--transport streamable-http`, with `--host`, `--port`, `--path` and repeatable `--allowed-host` for a tunnel's public name). In HTTP mode the Meta token comes only from each request's `Authorization: Bearer` header. It is never cached, and there is no fallback to `META_ACCESS_TOKEN`, the `--login` cache or app credentials. A `meta_access_token` tool argument is refused on every tool, and uvicorn's access log is off. stdio stays the default and is unchanged.
- `list_value_rule_sets` and `read_value_rule_set`: read an ad account's value rule sets (`act_<id>/value_rule_set`) and the rules inside a set (each rule's name, adjustment and status; Meta does not return the condition a rule matches).
- `create_ad_set` and `update_ad_set` accept `value_rule_set_id` to attach a value rule set; on `update_ad_set` detaching now takes `send_empty` (see Changed). `read_ad_set` and `list_ad_sets` now return `value_rule_set_id`.
- `create_ad_creative` accepts `display_link`, the display URL shown under single image and video ads (sent as `link_data.caption` for images and `call_to_action.value.link_caption` for videos).

### Fixed

- **`--login` no longer asks for `instagram_basic` or `threads_business_basic`.** Facebook rejected them as invalid scopes and stopped the login. `META_AUTH_SCOPE` still overrides the list.
- **`--login` without a Meta app now says what it needs** instead of opening Facebook with `client_id=MISSING_META_APP_ID`, which only shows "Invalid App ID". It names `META_APP_ID` and `META_APP_SECRET` and the redirect URI to register, and points out that a token in `META_ACCESS_TOKEN` doesn't need `--login` at all. With an app ID but no `META_APP_SECRET`, it now says so before opening Facebook, instead of failing silently at the code exchange.
- **The `--login` token is written safely.** It goes to a new 0600 temp file (`O_EXCL|O_NOFOLLOW`), which is then renamed over the cache, so a symlink at the cache path is replaced rather than written through.
- **Nothing is created on the host at import (Errata's nit on #16).** The `~/.config/armavita-meta-ads-mcp` folder is made only when server.log is first written (stdio), or when a `--login` token is saved, and then with 0700 permissions. HTTP mode creates no folder at all.
- **Untrusted image bytes are handled with limits (ADS-62, security).**
  - Pillow opens only JPEG, PNG, WEBP and GIF. An EPS in a creative can no longer make Pillow launch Ghostscript, which would inherit the server's environment.
  - Images over 40 megapixels are refused before decoding. Pillow's default only warned up to twice its limit, and a 20 KB PNG could reach ~900 MB of memory.
  - Image downloads ask for uncompressed bytes and refuse any compressed response, stream, stop at 30 MB (Meta's ad image limit), and have one 60-second deadline for all attempts together. A too-big response isn't retried.
  - `upload_ad_image_asset` refuses base64 over 30 MB, and checks the decoded bytes are a JPEG, PNG, WEBP or GIF within the limits before sending them. A path that isn't a file is never sent to Meta as if it were image bytes, and the reply doesn't echo it. The check runs in linear time. Local files are read with a cap, not stat-then-read.
  - `upload_ad_video_asset` refuses local files over 1 GB (it sends the file in one request) and points to `video_source_url` instead.
- **No token in any log (ADS-45, security).**
  - A redacting filter on every handler (server.log, root, the MCP SDK, httpx and uvicorn) rewrites messages, arguments and tracebacks. It removes `Bearer …`, `access_token=…`, `"access_token": …` and Meta-token-shaped strings.
  - The Graph error paths log only exception types.
  - In HTTP mode, uvicorn runs with the filter in its own log config, and its access log stays off.
  - In HTTP mode there is no `server.log`: the package logs to stderr only, so nothing collects quietly on the host or in a container. The switch happens before the first log line, and the file is opened lazily, so it's never created.
  - `server.log` is created 0600 (owner only), and an existing one is tightened to 0600 when it's opened.
- **The Meta token is sent only in the `Authorization: Bearer` header (ADS-44, security).** It used to travel as an `access_token` query parameter (GET/DELETE) or form field (POST). That way it could end up in URLs, proxy logs and exception messages. Any token-named key in a tool's params is dropped. Graph honours the header: probed Oct 28, a fake bearer gets error 190 "Cannot parse access token", while no token gets 2500.
- **Review follow-ups (ADS-64, ADS-66).**
  - Outside `ad_account_id` and `object_id`, ID arguments refuse `act_…` and `me`, so an object call can't be pointed at the ad account or the user. Before, `update_campaign(campaign_id="act_123", spend_cap=…)` would have set the account's spend cap.
  - `update_*` treat `status=""` as "unchanged".
  - The `value_rule_set_id: null` refusal now offers `"keep"`.
  - The OAuth callback logs only exception types.
- `update_ad_set`: an explicit `null` `value_rule_set_id` is now refused with a message (detaching now takes `send_empty`; leaving it out keeps). It used to be read as "not given" and silently changed nothing, while in Graph `null` detaches. Refusing it, instead of detaching, protects clients that send `null` for every unused optional field: a budget edit can never strip a value rule. The reply now says when a value rule set was attached or detached.
- **IDs can no longer reshape Graph requests (ADS-53, security).** Every tool's ID arguments must be plain IDs. `*_id` and `*_ids` allow only letters, digits and `_`; `ad_account_id` must be `act_<digits>` or digits, and `meta_user_id` must be `me` or digits. `make_api_request` also refuses any Graph path that isn't plain segments. Before, `update_ad(ad_id="321?status=ACTIVE", bid_amount=50)` activated the ad, and `custom_audience_id="77#"` on a remove-users call deleted the whole audience. Any argument mentioning `access_token` (for example `fields="name,access_token"`) is refused, and any response field whose name contains `access_token` (such as Page tokens) is redacted.
- **Status safety (ADS-54).** Following the house rules: everything is built paused, the user reviews before activating, and nothing is deleted.
  - `create_campaign`, `create_ad_set`, `create_ad` and `clone_campaign`/`clone_ad_set`/`clone_ad` always create PAUSED. A missing, null or `""` status means PAUSED (before, `status=""` replaced the default), and ACTIVE or any other value is refused with a message to activate later through the update tool.
  - `update_campaign`, `update_ad_set` and `update_ad` accept only ACTIVE or PAUSED (any case) and refuse DELETED and ARCHIVED.
  - `batch_products` refuses DELETE items.
  - `destructiveHint` is now true on `batch_products` and `update_account_controls`.
- **`--login` no longer writes secrets to server.log (ADS-55, security).**
  - The token exchanges POST the app secret, auth code and short-lived token in the body, not the URL.
  - Failures log only the exception type, the HTTP status and Graph's error code. Before, a network error logged the full URL with `client_secret` and `code`.
  - Only Graph code 190 on the cached login token clears the login. Before, any permission error (10) or code 102 deleted it.
  - The OAuth callback ignores `?error=` unless it carries this login's state, and prints callback text without control characters.
  - The unused `AuthManager.authenticate()`, which logged the full login URL, is removed.
- **HTTP mode no longer exposes the host (ADS-48, ADS-50, ADS-51, security).**
  - `search_web_content`, `read_web_content` (a process-wide, unauthenticated cache) and `export_ad_image_file` (writes to disk) aren't offered in HTTP mode.
  - `upload_ad_image_asset` treats `image_file_path` as base64 or a data URL only and never reads the filesystem. It refuses `image_source_url`, so uploads are base64-only.
  - `upload_ad_video_asset` refuses `video_file_path`. `video_source_url` still works, because Meta fetches it itself.
  - Image downloads (`read_ad_image`) fetch only https URLs on Meta's image hosts, with no redirects.
  - stdio is unchanged.
- `description_text` is now passed through on single video creatives as `video_data.link_description`; it was previously dropped.
- Removed the client-side 40-character headline and 125-character description checks. Those are Meta's recommended display lengths, not API limits, so valid creatives with longer text were being rejected before reaching the API. Meta still validates and reports genuinely invalid lengths.

## 1.2.0 — 2026-07-07

### Added

- New tool groups, bringing the surface to **78 tools**: account controls, custom audiences (incl. lookalikes and user management), catalogs & products, Conversions API (`send_capi_events`, datasets, quality), custom conversions, async insights jobs (incl. MMM CSV export), custom derived metrics, reach & frequency predictions, partnership / branded-content ad permissions, recommendations, and Threads accounts.
- MCP tool annotations (`readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint`) on all 78 tools.
- Cursor pagination (`page_cursor`) across all list streams; `create_report` follows insights cursor pagination end to end.
- Retry with exponential backoff for rate-limited Graph calls (rate limits retry any method; transient 5xx/transport errors retry idempotent GET/DELETE only).
- `default_conversion_value` support on custom conversion create/update/read.
- `level` validation on `create_insights_job`, matching `list_insights`.

### Changed

- v25 payload guards: `create_campaign`/`update_campaign` and `update_ad_set` drop non-writable fields (`campaign_budget_optimization`, `bid_cap`, `is_dynamic_creative` on update) and surface warnings instead of sending invalid params.
- `search_ads_archive`: `search_terms` is optional; requires at least one of `search_terms`/`search_page_ids`; v25 plural field names by default.
- `update_account_controls` sends `audience_controls`/`placement_controls` as whole objects per the v25 schema.
- Branded-content permissions moved to the Instagram User node; `grant_branded_content_ad_permission` replaces the former campaign-code tool.
- PII for CAPI events and Custom Audience uploads is normalized per Meta's field-specific rules (phone/DOB digits-only, city/state stripped of punctuation, zip without spaces/dashes) before SHA-256 hashing.

### Security

- OAuth login flow hardened: CSRF `state` nonce with fail-closed, constant-time validation; callback output HTML-escaped; token-leaking local `/token` route removed.
- Access tokens are redacted from returned URLs (including nested `paging.next`) and from logs; token cache written with `0600` permissions.
- Windows token-cache path falls back to the user home directory when `APPDATA` is unset.

## 1.1.0

- Meta Marketing API v25.0 baseline (`META_GRAPH_API_VERSION` override supported).
- Python 3.11+, `mcp[cli]==1.27.2`, stdio-only MCP transport.
