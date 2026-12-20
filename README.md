# Digitan Server

A self-hosted **Arcaea** game server built by fusing two upstream projects into one codebase:

- **Base:** [Lost-MSth/Arcaea-server](https://github.com/Lost-MSth/Arcaea-server) v2.13.0.1 — Arcaea 7.1.0 support and the latest upstream bug fixes.
- **Feature source:** `ArcaeaServerFork-main` (a v2.12.1.16 fork) — its exclusive gameplay systems, ported file-by-file onto the base.

The result is a single Flask + SQLite server that speaks the Arcaea client protocol, serves a web admin console, and adds the fork's world-map, insight and catalog features on top of the modern base.

## What it does

- **Game protocol server:** handles score upload, cloud save, world map, courses, purchases, presents, redeem codes, friend and multiplayer traffic over HTTP, plus the Link Play UDP/TCP protocol.
- **Web admin console:** a dark, English-only browser UI for browsing players/songs/characters/items, editing records, banning users, delivering presents and refreshing caches.
- **Data layer:** SQLite with an idempotent schema initializer, a song-file hash cache, and JSON-driven catalogs for songs, courses, world maps and stories.

## Features ported from the fork

| Feature | Where |
|---|---|
| Lephon Nell world map (4-phase, special steps `wall_impossible` / `special_lament_rain` / `wall_nell`) | `core/world.py`, `database/map_lephon_nell/`, `database/map/lephon_nell.json` |
| Insight state machine (`update_insight_state`, 3→5 / 4→6 transitions, character-72 linkage) | `core/character.py`, `core/user.py` |
| Idempotent submission tokens (sha256 digest prevents duplicate course/world score uploads) | `core/score.py`, `server/score.py` |
| Story / unlock catalogs (full cloud-save unlock expansion) | `core/save.py`, `database/init/story.json` |
| Course catalog metadata (`is_bypass_purchases_allowed`, `requirement_not_met_hidden`, `is_fullfilled` projection) | `core/course.py` |
| SQLite song-file cache (`song_cache.db`, WAL) | `core/download.py` |
| Items `MemoryBoostTicket`, `CustomBanner` | `core/item.py` |
| JSON config injection (`ARCAEA_JSON_CONFIG_PATH`) | `main.py` |
| Offline download decryptor (AES-128-GCM) | `tools/download_file_codec.py` |
| Legacy story-catalog extractor | `tools/import_story_catalog.py` |
| Compatibility test suite (312 tests) | `tests/` |

## Features kept from the base (v2.13.0.1)

- Arcaea 7.1.0 support, new partners and awakening forms.
- Modern potential system (Best-10/50 weighting, clear bonus).
- World Parallel mode and refreshed Link Play protocol.
- nginx / S3 remote download, split content bundles, Gunicorn deployment.
- Admin API surface, world-ranking switch, numerous bug fixes.
- `_skill_stream_palette` (NENE & silky6 clear bonus).

## Quality work done on the fusion

- Passwords upgraded to PBKDF2-SHA256 (200k iterations, per-user salt) with transparent re-hash of legacy SHA-256 hashes on login; the API login path was fixed to use the same verifier.
- Random `SECRET_KEY` generation and a startup warning when the admin password is still the default.
- Rate limits on score upload and world map, constant-time admin session checks with TTL, Bearer-scheme validation, bare-except and column-regex guards.
- All server comments and command-line output translated to English; the web UI made English-only and monochrome.

## Running

No config file is required; defaults live in `core/config_manager.py` (port 8000).

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py
```

Run the test suite:

```bash
.venv/bin/python -m unittest discover tests
```

Keep the chart table in sync with an upstream song database:

```bash
node tools/update_chart.js database/arcaea_database.db <raw-json-url> [--rename] [--dry-run]
```

## Notes

- Insight and Lephon Nell follow the fork's implementation (it is more granular).
- The test suite expects fork (v2.12.1.16) behaviour, so failures against the v2.13.0.1 base are base differences, not fusion bugs.
- Five fork tables were added to the schema: `world_submission`, `course_submission`, `user_world_map`, `world_play_context`, `course_catalog_metadata`.

## License

[MIT](LICENSE) © Lost (original). Fusion modifications carry the same license.