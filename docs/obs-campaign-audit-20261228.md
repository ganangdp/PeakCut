# OBS Library and campaign regression audit — 2026-12-28

Scope: existing local OBS Library and campaign changes since 75e5d2a. Review included owner-only verified-admin gate, source path/descriptor protection, opt-in transcript/frame AI consent, separate confirmed private upload/scheduling flow, account-scoped YouTube adapter and cookie isolation, campaign style, watermark and payout configuration. No production configuration, recordings, credentials or volumes included.

Test: current snapshot in existing app image, isolated network-none/non-root container, synthetic fixtures, 1 CPU / 1.5 GiB, no production volumes. Full runner: 84 groups, 1,928 PASS markers including OBS (90), admin routes (41), YouTube adapter (65), campaign style, account-scoped auth, and legacy tests. Five failures initially:

- Queue load: measured 74% vs threshold 82% in CPU-limited container. The remaining eight assertions passed. Do not saturate production to reproduce.
- Update notice: isolated snapshot omitted .git; rerun with synthetic HEAD passed on both baseline and current.
- No-limits live test: missing speech model, identical baseline/current failure.
- Facecam test: baseline and current both fail detector expectations with same environment. Facecam remains known unresolved.
- ASR worker: baseline and current both fail missing response `pieces`. Not newly introduced but remains unresolved.

Additional tests: repeated Clip Settings toggle passed; synthetic video browser regression passed 390×844, 360×640, 720×390 touch and 1280×800 desktop. `git diff --check` and tested-source content comparison passed. This audit does not claim a fully green suite or production readiness. No deployment/push; fix pre-existing facecam/ASR and environment-specific tests separately before a release.
