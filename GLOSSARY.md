# PhotoDrive Gallery

Photo gallery extension built on `hoangdiep99/DriveFlow` for an internal photography and retouching team browsing, inspecting, and managing Google Drive image folders.

## Language

**Drive Folder**:
A single Google Drive folder at the currently open hierarchy level that acts as the browsing unit for **Gallery Mode** without flattening subfolders.
_Avoid_: Album, collection, virtual folder

**Gallery Mode**:
A visual browsing mode inside the Drive Explorer tailored for large photo folders, thumbnail sizing, media filtering, and visual inspection of a **Drive Folder**.
_Avoid_: Grid view, Extra Large icons

**Photo Asset**:
An image file (standard raster or **RAW Asset**) inside a **Drive Folder** that can be inspected in **Gallery Mode** and the **Lightbox**.
_Avoid_: Media item, file entry

**RAW Asset**:
A camera raw or layered source image (such as `.cr3`, `.arw`, `.nef`, `.dng`, `.psd`) that may lack a Drive thumbnail and appears as a metadata placeholder in the **Lightbox**.
_Avoid_: Unpreviewable file, broken image

**Lightbox**:
A full-overlay viewer showing a **Photo Asset** at 2048px preview resolution with zoom, pan, slideshow, and in-place light actions without downloading the original file.
_Avoid_: Preview modal, Studio Lightbox, image popup

**Pixel Cache**:
A bounded local disk LRU store (100–200 MB) holding fetched thumbnail and 2048px preview bytes keyed by file identity, modification time, and size variant.
_Avoid_: Image cache, browser cache, metadata cache

**Local Editor Handoff**:
A one-way action that downloads the original **Photo Asset** into the **Edit Cache** and opens it in a configured local photo editor (such as Lightroom or Photoshop) with no automatic re-upload or sync.
_Avoid_: Round-trip edit, sync edit, live edit

**Edit Cache**:
A dedicated local working folder holding original files downloaded for **Local Editor Handoff**, separate from the general download directory.
_Avoid_: Temp folder, download folder

**Client Share Link**:
A public view-only Google Drive share link automatically created and copied to the clipboard after an upload completes, used by clients to view delivered folders directly on Google Drive web.
_Avoid_: Gallery link, customer portal link

**Cross-Account Copy**:
Server-side transfer of files between different Google accounts, owned outside this app by `DriveLink-Desktop`.
_Avoid_: Account sync, Drive migration
