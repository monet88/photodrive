# Keep Cross-Account Copy in DriveLink-Desktop and cut two-way sync permanently

Cross-account server-side copying remains in `Quhuy007/DriveLink-Desktop` (Windows, C#/.NET 10) rather than being rebuilt or actively maintained inside the gallery app, and two-way folder/file synchronization is permanently out of scope. Local editing is strictly one-way **Local Editor Handoff** (download original to **Edit Cache** and launch editor); photographers upload exported results explicitly when ready.

## Considered Options

- **Adopt `DriveFlow`'s built-in `core/transfer.py` as the primary cross-account copier**: Already exists in Python, but lacks `DriveLink-Desktop`'s crash-safe `GrantJournal.cs` for guaranteed temporary-permission revocation.
- **Add round-trip file watching for Local Editor Handoff**: Risks conflicting with Lightroom/Photoshop catalog and export workflows and reintroduces two-way sync failure modes.

## Consequences

- `DriveFlow`'s existing `core/transfer.py` code is left untouched to avoid regression risk rather than deleted or expanded.
- No file watcher or background upload sync daemon will be designed or built for edited local files.
