# Changelog

## 2.0.5 — 2026-12-30

- Record each verified archive export as a private local checkpoint (mode, date, archive ID, incrementals since last full)—never paths or installation identity, and never inside portable ZIPs.
- Surface last verified export and a full-checkpoint recommendation in Constellation stats and the Archive panel (after 30 days or 7 incrementals since the last full).

## 2.0.4 — 2026-12-25

- Enrich The Thread with factual suit and Major Arcana window observations alongside card returns.
- Persist the exact Thread text and evidence selected for the day; use the card title and correct singular/plural day wording.
- Keep window Threads bound to canonical Daily Oms; redraws may still note a returning card without restating daily counts.

## 2.0.3 — 2026-12-20

- Add cryptographically bound incremental archive export, verification, and import chains (`--base` from full root to immediate parent).
- Keep full archives as the default self-contained checkpoint; reject incomplete, reordered, or conflicting incremental parents before publishing.

## 2.0.2 — 2026-09-22

- Bound portable archive imports to practical Ominity-sized member, manifest, per-file, and cumulative expanded-byte limits.
- Enforce expanded-byte limits again while streaming into private staging and reject compressed archive bombs before publishing any data.

## 2.0.1 — 2026-09-20

- Reject archived Daily Oms with card IDs outside the bundled 78-card deck before import or export.
- Validate PNG witness image data and stored dimensions consistently during drawing, export, verification, import, and historical viewing.

## 2.0.0 — 2026-09-20

- Added a deterministic daily experience to all 78 cards: authored lenses, highlighted symbols, daytime and evening prompts, and a factual Return thread when a card reappears.
- Added restrained machine-aware variation to the original art. The card, orientation, and meaning remain independent of machine activity. Each new Daily Om retains its exact SVG master and lossless PNG witness.
- Added permanent canonical daily history, a separate bounded redraw log, private Machine Eras, verification status, and Constellation with 78-card frequencies, time windows, historical views, and era browsing.
- Added a private morning/evening journal and full, self-contained archive export, verification, and import. Imports verify every member and preserve conflicting local daily records.
- Preserved earlier readings as legacy records without claiming that reconstructed artwork is original. The optional local Zephyr summary can use the selected reflective context without machine telemetry.

## 1.1.0 — 2026-09-19

- Replaced the pip illustrations with 78 original symbolic tableaux. Each card now has a larger art window, layered visual depth, and a specific observation on its reading side.
- Redrew the card back as a celestial observatory and enlarged the on-screen card while keeping the clean Noto lettering and smooth turn and close motion.
- Kept the full deck theme-aware in dark and light Omarchy palettes. Art source changes now invalidate the local theme cache so updated illustrations appear immediately.

## 1.0.0 — 2026-09-19

- Redrew the 78 original cards with larger scenes, more distinct suit compositions, stronger symbols, and crisp Noto Serif/Sans lettering.
- Rendered SVG faces at the active display scale, with extra resolution for fractional scaling. Retained live dark and light theme palettes and readable contrast.
- Replaced the translucent draw crossfade with an opaque card-back-to-art turn. Refined the art-to-reading flip, card edge, entrance, and close motion.
- Enlarged and sharpened the in-card reading typography. The optional Zephyr adapter and daily draw behavior remain compatible.

## 0.2.0 — 2026-09-19

- Introduced theme-aware cached card art and the card-first flip reading.

## 0.1.0 — 2026-09-19

- Added the original 78-card daily tarot deck, bar entry, desktop widget, and optional local summary adapter interface.
