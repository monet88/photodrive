# Research: `pywebview` Local Image Serving, Google Drive Thumbnails, and macOS/Windows Packaging & Editor Launch

> **Ticket**: `monet88/photodrive#3` (`wayfinder:research`)
> **Primary sources audited**:
> - `hoangdiep99/DriveFlow` (`main` @ `8d2b6abba940`): `main.py`, `requirements.txt`, `core/config.py`, `core/drive_auth.py`, `core/uploader.py`, `ui/app.js`, `ui/index.html`, `tests/test_core.py`, `build/build_win.bat`, `build/build_mac.sh`, `build/installer.iss`, `.github/workflows/build.yml`, `README_MAC.md`
> - `Tpdriver-app/TPDriver` (`main` @ `c4bbb83bcb52`): `tpdriver/drive.py`, `tpdriver/system.py`
> - `r0x0r/pywebview` (tags `5.4`, `6.2.1`, and `master` / upcoming `7.0`): `webview/__init__.py`, `webview/http.py`, `webview/window.py`, `webview/util.py`, `webview/platforms/cocoa.py`, `webview/platforms/edgechromium.py`, `docs/guide/migration.md`
> - Official platform docs: Apple Developer Documentation (ATS / `NSAppTransportSecurity` / `NSAllowsLocalNetworking` / `NSExceptionDomains`), Microsoft Learn (WebView2 local content & flags), MDN (Mixed Content / Secure Contexts), Google Drive API v3 Reference & Guides, Google Drive Help, Google Cloud App Engine Images API / Google Photos API docs, macOS `open(1)` man page, Adobe HelpX.

---

## Executive Summary & Decisions

1. **Pixel Cache local serving (chosen: dedicated loopback `http://127.0.0.1:<ephemeral_port>` `ThreadingHTTPServer`)**: `DriveFlow` loads `ui/index.html` over `file://` without starting `pywebview`'s HTTP server (`main.py:1275,1394`). Serving **Pixel Cache** bytes from a dedicated stdlib `ThreadingHTTPServer` bound to `("127.0.0.1", 0)` with HTTP/1.1 keep-alive, a per-session secret path token, `Host`-header validation, strong `ETag` + `Cache-Control: private, max-age=86400, immutable`, and suppressed `sys.stderr` logging (required under PyInstaller `--windowed` on Windows) avoids coupling to `pywebview`'s `BottleServer` internals (which disable caching and lack clean shutdown/DNS-rebinding guards in `5.4`/`6.2.1`). On macOS 14+, `build/build_mac.sh` **must** inject `NSAppTransportSecurity` (`NSAllowsLocalNetworking = true` plus `NSExceptionDomains["127.0.0.1"].NSExceptionAllowsInsecureHTTPLoads = true`) into `Info.plist` before `codesign`, because Apple stopped allowing cleartext IP-address connections by default in macOS 14 and `pywebview`'s runtime `infoDictionary()` mutation cannot be relied upon inside frozen `.app` bundles. Also pin `pywebview>=5.0,<7.0` in `requirements.txt` because `pywebview` 7.0 flips `ALLOW_FILE_URLS` to `False`.
2. **Google Drive `thumbnailLink` & RAW Assets**: Always fetch `thumbnailLink` server-side in Python with `Authorization: Bearer <token>` (and `X-Goog-Drive-Resource-Keys` when present), retry once on `401` via `force_refresh_token()`, treat `403`/`404`/`410` (non-quota) as an expired short-lived URL and refresh metadata once via `files.get`, and pace/backoff on `429` or quota `403` (`rateLimitExceeded`/`userRateLimitExceeded`). Rewrite `=s<N>` safely by host/query shape (`lh*.googleusercontent.com` path suffix vs `docs.google.com/feeds/vt?...&sz=s220` query param), falling back from `=s2048` -> `=s1600` -> original link. Request `thumbnailVersion` and raw `modifiedTime` in `DriveExplorer.list_folder` for **Pixel Cache** keys (currently `uploader.py:216` truncates `modifiedTime` to 16 chars / minute precision). Check `bool(thumbnailLink)` rather than extension alone for **RAW Assets**, and remove the `x.thumbnailLink` filter in the **Lightbox** so **RAW Assets** without thumbnails still open with metadata and **Local Editor Handoff** actions.
3. **macOS CI & Local Editor Handoff**: `.github/workflows/build.yml` has `continue-on-error: true` on `build-macos-arm64` (`build.yml:58`), runs zero `pytest` checks despite 40+ tests in `tests/test_core.py`, and `build/build_mac.sh:47-48` hardcodes `CFBundleShortVersionString 2.7.11` while omitting ATS keys. Both build scripts already bundle `--add-data "ui..."`, so modular JS/CSS files added inside `ui/` are packaged automatically. `core/config.py:59-71` still stores config under `"DriveDownloader"` (`%APPDATA%\DriveDownloader` / `~/Library/Application Support/DriveDownloader`); place **Pixel Cache** in OS-appropriate cache dirs (`%LOCALAPPDATA%\DriveDownloader\pixel_cache` / `~/Library/Caches/DriveDownloader/pixel_cache`) and keep **Edit Cache** separate from `download_dir`. Launch editors with `shell=False` argv lists: `[editor_exe, abs_file]` + `os.startfile(abs_file)` fallback on Windows; `open -a <app_or_path> <abs_file>` (or `open -b <bundle_id> <abs_file>` for Adobe yearly version resilience) + `open <abs_file>` fallback on macOS, plus a "Reveal in Explorer / Finder" companion action for catalog-based Lightroom Classic workflows.

---

## 1. Cross-Platform Local Image Serving for Pixel Cache

### 1.1 How `DriveFlow` Currently Boots `pywebview`

Primary source inspection of `hoangdiep99/DriveFlow@8d2b6abba940`:

- **Resource resolution (`main.py:41-45`)**: `get_resource_base()` returns `Path(sys._MEIPASS)` when `getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")`, otherwise `Path(__file__).resolve().parent`.
- **Window creation (`main.py:1267-1287`)**:
  ```python
  ui_path = get_resource_base() / "ui" / "index.html"
  create_kwargs = {
      "title": f"{APP_NAME} {APP_VERSION}",
      "url": ui_path.as_uri(),  # <-- file:// URI
      "js_api": bridge,
      ...
  }
  window = webview.create_window(**create_kwargs)
  ```
- **Event loop start (`main.py:1394`)**: `webview.start(debug=False)` — `http_server` is omitted and defaults to `False`.
- **Single-instance socket (`main.py:1210-1242`)**: Already binds `127.0.0.1:47921` for wake-up signaling; `on_closing()` (`main.py:1291-1309`) hides to tray on Windows unless `bridge._force_quit` is `True`.
- **UI state (`ui/app.js`)**: Uses zero `localStorage` or `sessionStorage`; all state is persisted in `settings.json` via Python.
- **Current thumbnail rendering (`ui/app.js:1489-1492, 2568-2586`)**: Renders bare `<img src="${it.thumbnailLink}" referrerpolicy="no-referrer" loading="lazy" onerror="this.style.display='none'" />` directly from the WebView and rewrites `=s\d+` to `=s1600` in the **Lightbox** — unauthenticated, uncached, and silently dropping expired or access-restricted thumbnails.

Verified against `r0x0r/pywebview` (`webview/util.py:290-296`, `webview/__init__.py:353-373`, `webview/window.py:718-728` across `5.4`, `6.2.1`, and `master`):

```python
def is_local_url(url: str | Callable[..., Any] | None) -> TypeGuard[str]:
    if not url or not isinstance(url, str):
        return False
    return not (
        url.startswith(('http://', 'https://', 'file://'))
        or urllib.parse.urldefrag(url)[0] == 'about:blank'
    )
```

Because `ui_path.as_uri()` begins with `file://`, `is_local_url()` returns `False`. **`DriveFlow` currently runs on a `file://` document origin with no `pywebview` HTTP server running.**

> **Version hazard (`requirements.txt:1` pins `pywebview>=5.0` unbounded)**:
> Latest PyPI release is `6.2.1` (2026-04-15), where `webview.settings['ALLOW_FILE_URLS']` defaults to `True` (`r0x0r/pywebview@6.2.1`, `webview/__init__.py:121`). On `r0x0r/pywebview@master` (upcoming `7.0`), `ALLOW_FILE_URLS` flips to `False` (`webview/__init__.py:130`, `docs/guide/migration.md`), setting `allowFileAccessFromFileURLs = False` on macOS `WKWebView` (`webview/platforms/cocoa.py:896-898`). Pin `pywebview>=5.0,<7.0` immediately, or explicitly migrate `ui/` off `file://` before upgrading to `7.0`.

### 1.2 Mechanism Comparison

| Criterion | (a) Dedicated Loopback `ThreadingHTTPServer` (`127.0.0.1:0`) | (b1) `pywebview` Built-in `http_server=True` (Static) | (b2) `pywebview` Custom Bottle WSGI App (`url=app`) | (c) Base64 `data:` URIs over `pywebview.api` |
| --- | --- | --- | --- | --- |
| **Dynamic Drive OAuth proxy + disk LRU (Pixel Cache)** | Full native control; intercepts cache misses, streams cached files directly | **Impossible** — static files only under single `root_path`; `_can_serve` raises `SecurityException` outside `ui/` (`window.py:694-716`) | Possible via Bottle routes | Possible in Python, bad transport |
| **HTTP Caching (`Cache-Control`, `ETag`, `304`)** | Full control (`private, max-age=86400, immutable`, `ETag`, `304`) | **Actively disabled** — `BottleServer` hardcodes `Cache-Control: no-cache, no-store, must-revalidate` (`http.py:127-129` in `5.4`/`6.2.1`, `135-137` in `master`) | Must manually set headers per route | **None** — re-transfers & re-decodes every render |
| **HTTP/1.1 Keep-Alive & Streaming / `Range`** | `protocol_version = "HTTP/1.1"` + `Content-Length` enables socket reuse; trivial `Range`/`206` & streaming | `wsgiref` single-request close; `bottle.static_file` handles `Range` only for static files | `wsgiref` lacks persistent HTTP/1.1 keep-alive; extra WSGI overhead | **No streaming, no native `<img loading="lazy">` abort**; +33% wire/RAM bloat, blocks JS-Python bridge |
| **Port allocation & shutdown safety** | Kernel `("127.0.0.1", 0)` atomic port; `daemon_threads = True`; explicit `shutdown()` on quit | `5.4`/`6.2.1` uses racy `_get_random_port()` bind-close-rebind (`localhost` vs `127.0.0.1`) & lacks `stop()` and `daemon_threads = True` (`5.4/http.py:43-68,157-160`) | Same `5.4`/`6.2.1` `BottleServer` limitations (only fixed in `master`/7.0) | No port needed |
| **DNS rebinding & cross-app isolation** | Built-in `Host` header check (`127.0.0.1:<port>`) + per-session 256-bit path token (`hmac.compare_digest`) | No `Host` check in `5.4`/`6.2.1` (`_host_checked` only added in `master/http.py:65-83`) | Must write custom WSGI middleware + still exposed to `pywebview` server changes | Isolated to `pywebview` JS API |
| **CORS / Origin with `DriveFlow` `file://` UI** | `<img>` without `crossorigin` is a no-CORS subresource load — works from `file://` on both WebView2 & `WKWebView` | Requires switching `main.py` off `file://` | Same origin for UI + images, but changes UI boot & couples `main.py` to `bottle` | Same-document string (no CORS) |
| **Dependencies & `pywebview` coupling** | **Zero external deps** (Python stdlib `http.server`); immune to `pywebview` 5/6/7 internals | Coupled to `pywebview` internals | Coupled to `bottle` + `pywebview` internal `BottleServer` lifecycle | Coupled to `pywebview.api` serialization |

### 1.3 Platform Security Verification: CORS, Mixed Content, ATS, and PyInstaller Frozen Apps

1. **Windows WebView2 (`file://` -> `http://127.0.0.1:<port>`)**:
   - Microsoft Learn (*Using local content in WebView2 apps*, `https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/working-with-local-content`): Documents that `file://` documents have unique per-path origins and cannot perform cross-origin `XMLHttpRequest`/`fetch` without CORS headers, whereas standard subresource `<img src="http://127.0.0.1:<port>/...">` elements without a `crossorigin` attribute load without CORS preflight.
   - **Mixed content**: MDN (*Mixed content*, `https://developer.mozilla.org/en-US/docs/Web/Security/Defenses/Mixed_content`) confirms loopback addresses (`http://127.0.0.1/`, `http://localhost/`) are treated as potentially trustworthy / secure origins and are not blocked as mixed content.
   - **Local Network Access (LNA) checks**: Microsoft Learn (*WebView2 browser flags*, `https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/webview-features-flags`) confirms `msWebViewAllowLocalNetworkAccessChecks` is **disabled by default** in WebView2.
   - **PyInstaller `--windowed` frozen trap on Windows**: Verified in `r0x0r/pywebview` (`webview/http.py:8-14`, both `5.4` and `6.2.1`/`master`): under `pythonw.exe` or PyInstaller `--windowed` (`build/build_win.bat:17,44`), **`sys.stdout` and `sys.stderr` are `None`**. Because Python's `BaseHTTPRequestHandler.log_message()` writes to `sys.stderr`, an unoverridden handler crashes on every request (`AttributeError: 'NoneType' object has no attribute 'write'`). The handler **must** override `log_message()` to a no-op or `logging.Logger`, and swallow `BrokenPipeError` / `ConnectionResetError` / `ConnectionAbortedError` when rapid **Gallery Mode** scrolling cancels in-flight image sockets.

2. **macOS `WKWebView` & App Transport Security (ATS)**:
   - **Critical macOS 14+ ATS rule (Apple Developer Documentation)**:
     - `NSAllowsLocalNetworking` (`https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsallowslocalnetworking`):
       - macOS 10.12–13: ATS allowed unqualified domains, `.local`, and IP addresses by default.
       - **macOS 14+ (Sonoma, Sequoia, Tahoe)**: *"In iOS 17, iPadOS 17, and macOS 14, ATS no longer allows connections to IP addresses by default. Add individual IP addresses and classless inter-domain routing (CIDR) ranges in the `NSExceptionDomains` dictionary."*
     - `NSExceptionDomains` (`https://developer.apple.com/documentation/bundleresources/information-property-list/nsapptransportsecurity/nsexceptiondomains`): Confirms that starting in macOS 14, IPv4 addresses (e.g., `127.0.0.1`, **without** a port number) are valid keys in `NSExceptionDomains` with `NSExceptionAllowsInsecureHTTPLoads = YES`.
     - `Preventing Insecure Network Connections` (`https://developer.apple.com/documentation/security/preventing-insecure-network-connections`): Confirms `NSAllowsLocalNetworking` does **not** require App Store justification (unlike `NSAllowsArbitraryLoads` / `NSAllowsArbitraryLoadsInWebContent`), and preserves strict HTTPS/TLS ATS enforcement for all external domains.
   - **Why `pywebview`'s runtime Cocoa hack is NOT sufficient**: `r0x0r/pywebview` (`webview/platforms/cocoa.py:63-67`) mutates `NSBundle.mainBundle().infoDictionary()` at import time to set `NSAllowsArbitraryLoads = YES`. In frozen PyInstaller `.app` bundles on macOS 14+, `WKWebView` performs networking in the out-of-process `com.apple.WebKit.Networking` XPC helper, which enforces ATS from the bundle's on-disk `Info.plist`, not in-memory Python mutations. Real-world PyInstaller + `pywebview` apps on macOS 14 silently fail to load `http://127.0.0.1:<port>` until `Info.plist` declares ATS keys explicitly.
   - **Required `Info.plist` keys (added in `build/build_mac.sh` before `codesign`)**:
     ```xml
     <key>NSAppTransportSecurity</key>
     <dict>
       <key>NSAllowsLocalNetworking</key>
       <true/>
       <key>NSExceptionDomains</key>
       <dict>
         <key>127.0.0.1</key>
         <dict>
           <key>NSExceptionAllowsInsecureHTTPLoads</key>
           <true/>
         </dict>
       </dict>
     </dict>
     ```
     (Do **not** set `NSAllowsArbitraryLoads = true` in `Info.plist`; keep external HTTPS protected.)

### 1.4 Recommendation (Part 1)

Commit to **Option (a): a dedicated loopback `ThreadingHTTPServer` in `core/pixel_cache_server.py`**:
- Bind strictly to `("127.0.0.1", 0)` with `daemon_threads = True` and `allow_reuse_address = True`; expose the base URL + per-session token (`secrets.token_urlsafe(32)`) to the UI via `AppBridge.get_initial_state()` (`main.py:145-157`).
- Route format: `http://127.0.0.1:<port>/v1/<token>/img/<account_key>/<file_id>?s=<size>&v=<cache_ver>` (use `hmac.compare_digest` on `<token>` and verify `Host == f"127.0.0.1:{port}"`; reject anything else with `403`).
- Set `protocol_version = "HTTP/1.1"` and send exact `Content-Length`, `Content-Type`, `ETag: "<sha256_or_key>"`, `Cache-Control: private, max-age=86400, immutable`, `X-Content-Type-Options: nosniff`, and `Cross-Origin-Resource-Policy: cross-origin` (add `If-None-Match` -> `304 Not Modified`, plus optional `Range`/`206` support if serving larger previews).
- Keep `<img>` tags without `crossorigin` so `file://` -> `http://127.0.0.1` loads with zero CORS friction (if future code ever needs JS `fetch()` or `<canvas>` pixel readback, migrate `ui/index.html` itself onto the same `127.0.0.1:<port>` server rather than enabling `Access-Control-Allow-Origin: null`).
- Keep the server alive across Windows minimize-to-tray (`main.py:1296-1302`), and shut it down cleanly in `on_closing()` right before `_close_instance_socket()` (`main.py:1308`).

---

## 2. Google Drive `thumbnailLink` & RAW Asset Behavior

### 2.1 Official Drive API v3 Contract

Verified directly against Google Drive API v3 REST Resource: `files` (`https://developers.google.com/workspace/drive/api/reference/rest/v3/files`, updated 2026-07-14) and *Manage file metadata* (`https://developers.google.com/drive/api/guides/file`):

- **`thumbnailLink`** (`string`, output only):
  > *"A short-lived link to the file's thumbnail, if available. Typically lasts on the order of hours. Not intended for direct usage on web applications due to Cross-Origin Resource Sharing (CORS) policies. Consider using a proxy server. Only populated when the requesting app can access the file's content. If the file isn't shared publicly, the URL returned in `files.thumbnailLink` must be fetched using a credentialed request."*
- **`hasThumbnail`** (`boolean`, output only):
  > *"Whether this file has a thumbnail. This doesn't indicate whether the requesting app has access to the thumbnail. To check access, look for the presence of the `thumbnailLink` field."*
- **`thumbnailVersion`** (`string (int64)`, output only):
  > *"The thumbnail version for use in thumbnail cache invalidation."*
- **Scope requirement**: `DriveFlow/core/drive_auth.py:21` requests `https://www.googleapis.com/auth/drive` (full content access), which satisfies the content-access precondition for `thumbnailLink` (whereas metadata-only scopes like `drive.metadata.readonly` cannot populate `thumbnailLink`).
- **Existing `DriveFlow` metadata gap (`core/uploader.py:198,216`)**: `DriveExplorer.list_folder()` currently requests `id,name,mimeType,size,modifiedTime,webViewLink,shared,permissionIds,thumbnailLink,hasThumbnail` — it omits `thumbnailVersion` and `imageMediaMetadata(width,height,rotation,time)`, and line 216 truncates `modifiedTime` to `(f.get("modifiedTime") or "")[:16].replace("T", " ")` (minute precision). **Pixel Cache** keying must add `thumbnailVersion` and preserve full ISO `modifiedTime` (e.g., `modifiedTimeRaw`) so edits within the same minute still invalidate cached bytes.

### 2.2 Size Suffix Rewriting (`=s220`, `=s400`, `=s2048`, `-c`) & Non-`=s<N>` URL Shapes

- **Official vs. FIFE CDN convention**: The Drive API v3 reference does **not** formally document size-parameter rewriting on `thumbnailLink`; it is inherited from Google's `lh*.googleusercontent.com` dynamic image-serving proxy (FIFE), whose parameter grammar is officially documented in sibling Google APIs:
  - Google App Engine `get_serving_url` (`https://docs.cloud.google.com/appengine/docs/standard/python3/reference/services/bundled/google/appengine/api/images/get_serving_url`): Documents `=s<N>` (longest-edge resize preserving aspect ratio) and `=s<N>-c` (square center crop), with App Engine's API limit `IMG_SERVING_SIZES_LIMIT = 1600`.
  - Google Photos Picker API `baseUrl` (`https://developers.google.com/photos/picker/guides/media-items`): Documents `=w<W>-h<H>` and `=w<W>-h<H>-c` on `lh3.googleusercontent.com` with pixel range `[1, 16383]`.
- **Observed Drive `thumbnailLink` behavior & limits**:
  - Uploaded images/binaries normally return `https://lh[3-6].googleusercontent.com/<opaque-token>=s220` (often with `/drive-storage/...=s220`). Replacing `=s220` with `=s400`, `=s1600`, or `=s2048` works in practice (used by both `DriveFlow/ui/app.js:2572,2585` with `=s1600` and `TPDriver/tpdriver/drive.py:266-267` with `re.sub(r"=s\d+$", f"=s{size}", link)`).
  - Images smaller than the requested `s<N>` are not upscaled; Google does not publish a guaranteed upper bound for Drive `thumbnailLink` (and custom-uploaded `contentHints.thumbnail` docs specify 220px min / 1600px recommended / 2 MB max). Therefore, if a `=s2048` fetch returns `400` or `404` while the file is valid, fall back to `=s1600` and then the unmodified `thumbnailLink`.
  - Use `=s{size}` (aspect-ratio-preserving) rather than `=s{size}-c` (hard square crop) for both **Gallery Mode** and **Lightbox** so portrait/landscape framing stays intact; CSS `object-fit: cover` / `contain` handles visual framing without corrupting cached aspect ratios.
- **Non-`=s<N>` URLs DO occur** (verified in Google Issue Tracker `#163065199`, `https://issuetracker.google.com/issues/163065199`):
  - Google Workspace native files (Docs, Sheets, Slides) return `https://docs.google.com/feeds/vt?gd=true&id=<fileId>&v=<ver>&s=<sig>&sz=s220`, where size is a **query parameter** (`sz=s220`), not a trailing path suffix.
  - A naive `re.sub(r"=s\d+$", ...)` (as in `TPDriver/tpdriver/drive.py:267`) breaks when query parameters follow or when URLs lack a trailing `=s<N>`.
  - **Safe rewrite algorithm**: Parse with `urllib.parse.urlsplit`:
    1. If host matches `*.googleusercontent.com` or `*.ggpht.com`: replace trailing `=s\d+(?:-[a-z0-9-]+)?$` on `parts.path` with `=s{size}` (or append `=s{size}` if no `=s` suffix exists).
    2. Else if `sz` exists in `parse_qs(parts.query)`: replace `sz` with `f"s{size}"`.
    3. Else: use the URL unmodified.

### 2.3 Authentication, Expiry (`403`/`404`/`410`), and Rate-Limit (`429`) Handling

- **Credentialed fetching (`Authorization: Bearer`)**:
  - Official Drive API v3 docs explicitly require a credentialed request for non-public files (`files` reference above) and explicitly recommend a **proxy server** due to CORS.
  - Proven in `Tpdriver-app/TPDriver@c4bbb83bcb52` (`tpdriver/drive.py:116-124, 138-140, 266-269`): `DriveClient.thumbnail_bytes()` issues `requests.Session.request("GET", link, headers={"Authorization": f"Bearer {token}", ...})` (also forwarding `X-Goog-Drive-Resource-Keys` when present), refreshing once on `401`.
  - Even though some fresh `lh*.googleusercontent.com` URLs contain signed capability paths that happen to load unauthenticated, private Google Docs (`docs.google.com/feeds/vt`), domain-restricted Workspace files, and localhost/file-origin WebView requests return `403`/`404` or fail CORS without server-side Bearer auth. Always fetch from Python using `DriveAuthManager.get_access_token_for_account(email)` (`DriveFlow/core/drive_auth.py:330-334`) with a thread-local `requests.Session` connection pool.
- **Expiry duration & HTTP error codes**:
  - Google's official docs state only *"Typically lasts on the order of hours"* (no guaranteed SLA; ~6–8 hours is commonly observed in practice, never hardcode an assumption that links live 8 hours).
  - Expired `thumbnailLink` URLs return **`403 Forbidden`** (*"Your client does not have permission to get URL ..."*) or **`404 Not Found`** (including 302 -> 404 on `docs.google.com/feeds/vt` per Issue Tracker `#163065199`). `410 Gone` is not listed in Drive API v3's error reference (`https://developers.google.com/workspace/drive/api/guides/handle-errors`, updated 2026-09-03), but should be handled identically to `403`/`404` as a stale link.
- **Throttling & Quotas**:
  - Official Drive API quotas (`https://developers.google.com/workspace/drive/api/guides/quotas`, updated 2026-12-09): `1,000,000` quota units/min/project and `325,000` quota units/min/user/project; exceeding quotas returns **`403`** with JSON `reason: "userRateLimitExceeded"` or `"rateLimitExceeded"`, and backend burst checks return **`429 Too Many Requests`**. Google prescribes truncated exponential backoff with random millisecond jitter: `min((2^n) + random_ms, max_backoff)`.
- **Required Pixel Cache fetch state machine**:
  1. **Disk LRU hit** (keyed by `account_key + file_id + (thumbnailVersion or modifiedTimeRaw) + size`) -> stream immediately (`200` / `304`), zero network calls.
  2. **In-flight deduplication** (singleflight per cache key) -> concurrent WebView requests for the same tile wait on one upstream fetch instead of stampeding Drive.
  3. **Bounded worker pool + pacer** (4–6 concurrent upstream fetches + smooth spacing; cancel/deprioritize off-screen tiles) so opening a 1,000-photo **Drive Folder** does not trigger `429` bursts.
  4. **Status handling**:
     - `200`: validate `Content-Type` starts with `image/` (reject HTML login/error pages masquerading as 200), write atomically (`.tmp` -> `os.replace`) into **Pixel Cache**, enforce LRU cap (100–200 MB).
     - `401`: call `DriveAuthManager.force_refresh_token(email)` (`core/drive_auth.py:336-354`, already lock-deduplicated with a 5s cooldown) once and retry.
     - `403` / `404` / `410` (non-quota body): treat as expired `thumbnailLink` -> call `files.get(fileId, fields="thumbnailLink,hasThumbnail,thumbnailVersion,modifiedTime", supportsAllDrives=True)` **once**; if a fresh `thumbnailLink` returns, retry once; otherwise return `404` (negative-cache briefly, e.g., 30s, to prevent retry storms).
     - `429` or `403` with JSON `reason in {"rateLimitExceeded", "userRateLimitExceeded"}` or `500/502/503/504`: honor `Retry-After` if present, else truncated exponential backoff + jitter (`<= 3` retries for interactive thumbnails).

### 2.4 `hasThumbnail` Behavior on RAW Assets (`.cr3`, `.arw`, `.nef`, `.dng`, `.psd`)

- **Official Google Drive Help** (*Files you can store in Google Drive*, `https://support.google.com/drive/answer/37603?hl=en`):
  - Explicitly lists **Photoshop (`.PSD`)** and **`.TIFF` (best with RGB `.TIFF`)** among preview-supported image/Adobe formats alongside `.JPEG`, `.PNG`, `.GIF`, `.BMP`, `.SVG`.
  - **Does NOT list any camera RAW format** (`.CR2`, `.CR3`, `.ARW`, `.NEF`, `.DNG`, `.RAF`, `.ORF`, `.RW2`) or `.HEIC`.
- **Practical consequences**:
  - `.psd`: Usually produces `hasThumbnail=true` + `thumbnailLink` (when saved with Adobe's composite compatibility layer and within Drive preview size limits), otherwise `hasThumbnail=false`.
  - Camera RAW (`.cr3`, `.arw`, `.nef`, `.dng`, etc.): Not guaranteed by Google. Some RAW files with standard embedded JPEG previews get Drive thumbnails (`hasThumbnail=true`), while newer or compressed formats (notably Canon `.cr3`, Sony compressed `.arw`, Nikon HE `.nef`, large `.dng`) frequently return `hasThumbnail=false` and omit `thumbnailLink`.
  - Newly uploaded files also generate thumbnails asynchronously (`ui/app.js:1764-1766`, Google Issue Tracker `#328843683`), so `thumbnailLink` may be empty immediately post-upload.
- **Design rule for Gallery Mode & Lightbox**:
  - Follow Drive API v3 docs literally: **check `bool(item.thumbnailLink)`**, not file extension or `hasThumbnail` alone.
  - When a **RAW Asset** has `thumbnailLink`, display its cached preview with a clear format badge (`CR3`, `ARW`, `NEF`, `DNG`, `PSD`).
  - When `thumbnailLink` is empty, render a clean **RAW Asset** metadata card in **Gallery Mode** AND allow opening it in the **Lightbox** (currently blocked by `DriveFlow/ui/app.js:2598,2601` filtering `x.thumbnailLink`) showing filename, format badge, size, dimensions/modified time, Download, and **Local Editor Handoff** buttons.

---

## 3. macOS CI, Packaging, and Local Editor Handoff Constraints

### 3.1 Audit of `DriveFlow` CI & Build Scripts (`hoangdiep99/DriveFlow@8d2b6abba940`)

| File | Verified Current State | Gaps / Required Fixes |
| --- | --- | --- |
| `.github/workflows/build.yml` (121 lines) | Triggers only on `workflow_dispatch` and `v*` tags (`L3-7`). 3 Python 3.13 jobs: `build-windows` (`windows-latest`, `L13-54`), `build-macos-arm64` (`macos-latest`, `L56-88`), `build-macos-intel` (`macos-15-intel`, `L90-121`). | 1. **`continue-on-error: true` on `build-macos-arm64` (`L58`)** silently hides Apple Silicon build failures — remove it.<br>2. **Zero `pytest` execution**: `tests/test_core.py` (2,662 lines, 40+ `pytest` tests using `tmp_path`/`monkeypatch`) never runs in CI, and `pytest` is absent from `requirements.txt`. Add a PR/push test job (or pre-build `pytest` step on Windows + macOS). |
| `build/build_mac.sh` (67 lines) | Builds `--windowed` (implicit `--onedir`, avoiding deprecated `--onefile --windowed` on macOS) `.app` (`L29-43`) with `--add-data "ui:ui"` and `--add-data "assets:assets"` (`L41-42`). Patches `Info.plist` via `PlistBuddy` (`L45-51`), ad-hoc signs with `codesign --force --deep --sign - "dist/DriveFlow.app" \|\| true` (`L53-55`), creates UDZO `.dmg` (`L57-67`). | 1. **Missing `NSAppTransportSecurity` keys** in `Info.plist` — inject `NSAllowsLocalNetworking` + `NSExceptionDomains["127.0.0.1"]` **before** `codesign` (post-sign edits invalidate signatures).<br>2. **Hardcoded version `2.7.11`** (`L47-48`) — read `APP_VERSION` dynamically from `core/config.py` (like `build_win.bat:10`).<br>3. `\|\| true` on `codesign` (`L54`) hides signing errors; ad-hoc signing still triggers Gatekeeper *"unidentified developer"* (`README_MAC.md:21`, bypassed via right-click -> Open or `xattr -cr`), which is acceptable for an internal team unless Apple Developer ID + notarization is added later. |
| `build/build_win.bat` (54 lines) + `build/installer.iss` | Reads `APP_VERSION` from `core.config` (`L10`), runs PyInstaller twice: `--onedir --windowed` (`L17-24`, wrapped by Inno Setup `installer.iss`) + `--onefile --windowed` (`L44-51`), both passing `--add-data "ui;ui"` and `--add-data "assets;assets"`. | New JS/CSS modules placed inside `ui/` (e.g., `ui/gallery.js`, `ui/gallery.css`) are bundled automatically on **both** Windows and macOS; new Python modules under `core/` imported by `main.py` are auto-traced by PyInstaller. |
| `core/config.py:59-71` | `get_config_dir()` returns **legacy `"DriveDownloader"`** paths despite `APP_NAME = "DriveFlow"` (`L14`):<br>• Windows: `%APPDATA%\DriveDownloader`<br>• macOS: `~/Library/Application Support/DriveDownloader`<br>• Linux: `$XDG_CONFIG_HOME/DriveDownloader` | Keep `get_config_dir()` unchanged for `settings.json`/OAuth token backwards compatibility, but add a separate `get_pixel_cache_dir()` using OS cache roots:<br>• Windows: `%LOCALAPPDATA%\DriveDownloader\pixel_cache` (avoids bloating Roaming `%APPDATA%`)<br>• macOS: `~/Library/Caches/DriveDownloader/pixel_cache` (excluded from Time Machine/iCloud backups)<br>Keep **Edit Cache** in its own dedicated, user-configurable local folder (default e.g. `~/Pictures/PhotoDrive Edit Cache` or `<local_data>/edit_cache`), strictly separate from `download_dir` (`GLOSSARY.md`). |

### 3.2 Safe Process-Launch Invocations for Local Editor Handoff

Primary sources: macOS `open(1)` man page (`https://www.unix.com/man_page/osx/1/open/`), Adobe HelpX Lightroom Classic file locations & Photoshop external-editor docs (`https://helpx.adobe.com/cn/lightroom-classic/desktop/kb/preference-file-and-other-file-locations.html`, `https://helpx.adobe.com/cn/lightroom-classic/desktop/kb/troubleshoot-edit-in-errors.html`), `DriveFlow/main.py:450-467`, and `TPDriver/tpdriver/system.py:18-36`.

**Core safety rules (both OSes)**:
- **Never use `shell=True`** (Drive filenames frequently contain spaces, quotes, `&`, `%`, `^`, parentheses, and Vietnamese/Unicode characters).
- Verify `local_path.is_file()` and pass `str(local_path.resolve())` (absolute normalized path; prevents relative-path ambiguity and guarantees paths never begin with `-` on macOS).
- Keep the **Edit Cache** file intact on disk after spawning the editor (one-way handoff, no automatic re-upload or sync per `GLOSSARY.md`).

#### Windows Launch Matrix
1. **Configured editor executable (`.exe`)**:
   - Validate `editor_path.is_file()` and `editor_path.suffix.lower() == ".exe"`.
   - Common Adobe default locations (for auto-detection hints, while letting users pick any `.exe` via file dialog):
     - Photoshop: registry `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\Photoshop.exe` (documented by Adobe HelpX) or `C:\Program Files\Adobe\Adobe Photoshop *\Photoshop.exe`
     - Lightroom Classic: `C:\Program Files\Adobe\Adobe Lightroom Classic\Lightroom.exe` (or `Adobe Lightroom Classic.exe` on newer builds per Adobe HelpX)
     - Lightroom (Cloud Desktop): `C:\Program Files\Adobe\Adobe Lightroom CC\lightroom.exe`
   - **Safe invocation**:
     ```python
     subprocess.Popen([str(editor_exe), os.path.normpath(str(file_path.resolve()))], close_fds=True)
     ```
     *(Do **not** pass `CREATE_NO_WINDOW` to GUI editors; `CREATE_NO_WINDOW` is for console tools like `shutdown.exe`.)*
2. **Fallback (no editor configured or configured `.exe` missing/launch fails)**:
   ```python
   os.startfile(os.path.normpath(str(file_path.resolve())))
   ```
   (Matches `DriveFlow/main.py:463` and `TPDriver/tpdriver/system.py:23`.)
3. **Companion "Reveal in Explorer"** (proven in `TPDriver/tpdriver/system.py:32`):
   ```python
   subprocess.Popen(["explorer", "/select,", os.path.normpath(str(file_path.resolve()))])
   ```

#### macOS Launch Matrix
1. **Configured editor (`.app` bundle path, display name, or bundle ID)**:
   - Use `subprocess.run(..., check=False, capture_output=True, text=True, timeout=10)` rather than fire-and-forget `Popen`: macOS `open(1)` dispatches asynchronously via LaunchServices and exits immediately (unless `-W` is passed), so `returncode != 0` reliably catches missing/renamed apps and triggers fallback or an actionable UI error!
   - **By `.app` path or name** (works for any user-selected editor — Photoshop, Lightroom, Capture One, Affinity Photo):
     ```python
     res = subprocess.run(
         ["open", "-a", editor_app, str(file_path.resolve())],
         check=False, capture_output=True, text=True, timeout=10,
     )
     ```
   - **By stable Adobe bundle ID** (optional preset improvement — survives yearly version folder renames like `Adobe Photoshop 2025.app` -> `2026.app`, per `open(1)` `-b` flag and Adobe HelpX plist identifiers):
     - Adobe Photoshop: `open -b com.adobe.Photoshop <abs_file>`
     - Adobe Lightroom Classic: `open -b com.adobe.LightroomClassicCC7 <abs_file>`
     - Adobe Lightroom (Cloud Desktop): `open -b com.adobe.lightroomCC <abs_file>`
2. **Fallback (no editor configured or `open -a`/`-b` exits non-zero)**:
   ```python
   subprocess.run(["open", str(file_path.resolve())], check=False, capture_output=True, text=True, timeout=10)
   ```
   (Matches `DriveFlow/main.py:465` and `TPDriver/tpdriver/system.py:25`.)
3. **Companion "Reveal in Finder"** (proven in `TPDriver/tpdriver/system.py:34`):
   ```python
   subprocess.run(["open", "-R", str(file_path.resolve())], check=False, capture_output=True, text=True, timeout=10)
   ```

#### Important Adobe Lightroom Classic Behavioral Caveat
Unlike **Adobe Photoshop** (which opens JPEG/PNG/TIFF/PSD directly and opens **RAW Assets** directly in Adobe Camera Raw), **Adobe Lightroom Classic** is catalog-driven: passing an image path via `Lightroom.exe <file>` or `open -a "Adobe Lightroom Classic" <file>` opens Lightroom's **Import dialog** targeting the **Edit Cache** folder rather than opening the photo directly for editing (and Adobe's community/FastRawViewer reports note that when Lightroom Classic is already running, CLI-passed files may not always stay pre-checked in the Import dialog). Providing a one-click **"Reveal in Explorer / Finder"** action alongside **Local Editor Handoff** ensures photographers using Lightroom Classic can drag/import cleanly whenever needed.
