# Dedicated loopback HTTP proxy for Pixel Cache on `file://` UI

We serve **Pixel Cache** thumbnails (`=s400`) and **Lightbox** previews (`=s2048`) to `DriveFlow`'s `file://` WebView through a dedicated stdlib `ThreadingHTTPServer` bound to `127.0.0.1:0` (HTTP/1.1 keep-alive, per-session 256-bit path token, `Host` validation, `ETag` + `Cache-Control: private, max-age=86400, immutable`, suppressed `log_message()` for PyInstaller `--windowed`), while pinning `pywebview>=5.0,<7.0` and injecting macOS 14+ ATS keys (`NSAllowsLocalNetworking` + `NSExceptionDomains["127.0.0.1"]`) into `Info.plist` before `codesign`.

## Considered Options

- **`pywebview` built-in `http_server=True` / `BottleServer`**: Static-only mode blocks serving outside `ui/`; `BottleServer` in `pywebview` 5.4/6.2.1 hardcodes `Cache-Control: no-cache, no-store`, lacks persistent HTTP/1.1 keep-alive, uses racy port allocation, and lacks `Host` header validation.
- **Base64 `data:` URIs over `pywebview.api`**: Adds 33% payload/RAM bloat, blocks the JS-Python bridge during rapid scrolling, and loses native browser `<img>` caching and socket cancellation.
- **Bare `<img src="thumbnailLink">` in WebView (current `DriveFlow`)**: Cannot attach OAuth Bearer tokens, retry `429`/expired 8-hour URLs, or enforce a 100–200 MB disk LRU cache.

## Consequences

- `ui/gallery.js` must load as a classic `<script>` (not ES module) before `ui/app.js` because the UI stays on `file://`.
- All `<img>` tags pointing at `127.0.0.1` omit the `crossorigin` attribute so both Windows WebView2 and macOS `WKWebView` load them as standard no-CORS subresources.
- `build/build_mac.sh` must inject the `NSAppTransportSecurity` keys before running `codesign`, and `requirements.txt` must cap `pywebview<7.0` until `ui/` moves off `file://`.
