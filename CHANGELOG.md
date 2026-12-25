# LiteJelly Changelog

All notable user-facing changes to LiteJelly are recorded here.
Format: `## <major.minor.patch> — <YYYY-MM-DD>` followed by bullet items.

## 0.3.2 — 2026-12-25
- Fixed downloads with non-Latin filenames (music and books) so filenames and file bytes transfer intact.
- Fixed admin sign-in errors when using non-ASCII usernames.
- Hardened viewer sign-in timing so unknown usernames take the same password-hash time as valid ones.
- Fixed extension subtitle-list errors returning proper status codes (`403` / `404` / `424` / `502`) instead of `500`.
- Fixed non-finite audio delay values (like `NaN`) resetting cleanly to `0 ms`, and matched the player's audio delay menu range to the server's ±5000 ms limit.
- Clarified README notes for hardware encoding (removed VAAPI claim) and Screen Wake Lock (HTTPS / `localhost` only).

## 0.3.1 — 2026-12-25
- Update notifications in `start.py` and **Admin → Updates** now compare versions (`a.b.c`) and show release notes from `CHANGELOG.md` instead of raw git commits.
- `start.py` now keeps update success messages concise and prints git output only if an update fails.
- Documented the `a.b.c` SemVer bump rule and changelog workflow in `CONTRIBUTING.md`.

## 0.3.0 — 2026-12-25
- Added Aniyomi-style **Migrate** for extension titles to transfer library entries, episode watch progress, and tracker links across changed IDs or sources.
- Added per-episode watched/unwatched toggles and **Mark all watched / unwatched** bulk controls on Extensions.
- Added persistent episode/details caching with background refresh and a manual **Refresh** button on Extensions.
- Fixed online **Continue watching** so finishing an episode advances to the next unwatched episode and deduplicates legacy keys cleanly.
- Added watched-episode progress bars across Home, Extensions Browse/Search, Library, and Detail views.
- Enriched extension title details with ratings, descriptions, genres, year, and episode synopses from cached metadata providers (AniList / TVmaze).
- Added interactive `start.py` launcher with OS-aware first-run dependency setup, git update prompts, and **Admin → General → Updates** check button.
- Continue Watching titles now open the series page and set `?series=...&watch=...` in the URL so Back returns to the series page.
- Removed the legacy Chrome 55–84 floor and dead polyfills (`replaceChildren`, `padStart`, `Element.remove`, `no-flex-gap`).
