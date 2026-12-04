<div align="center">

<img src=".github/logo.png" width="96" alt="SoulBridge">

# SoulBridge

**Automated Soulseek bridge for Radarr & Sonarr — season packs, audio-language ranking, and crash-safe `ManualImport`.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Tests](https://github.com/ange1martin3z/SoulBridge/actions/workflows/tests.yml/badge.svg)](https://github.com/ange1martin3z/SoulBridge/actions/workflows/tests.yml)
[![Python 3.8+](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)](docker-compose.yml)
[![Sponsor](https://img.shields.io/badge/Sponsor-GitHub%20Sponsors-ea4aaa?logo=githubsponsors&logoColor=white)](https://github.com/sponsors/ange1martin3z)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-FFDD00?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/ange1martin3z)

</div>

---

**SoulBridge** connects [Radarr](https://github.com/Radarr/Radarr) and [Sonarr](https://github.com/Sonarr/Sonarr) to [slskd](https://github.com/slskd/slskd) with zero external Python dependencies. It searches Soulseek for tagged missing movies, TV seasons, and episodes, ranks peers by audio language and upload speed, monitors transfers, and triggers `*arr` `ManualImport` automatically.

## Why SoulBridge?

Sometimes what you are looking for turns up faster on Soulseek than on any tracker—and unlike BitTorrent, Soulseek uses direct peer-to-peer connections rather than public swarms where automated copyright bots harvest IPs en masse. In practice, the risk of an ISP notice is drastically lower than with public torrents.

> [!NOTE]
> Soulseek is not 100% anonymous: your IP is still visible to the peer you connect to. If you need full anonymity, use a VPN—exactly as you would with BitTorrent.

SoulBridge automates the tedious part: searching, scoring by audio language, queuing, waiting for full season packs, and handing completed files to Radarr/Sonarr.

## Architecture

```mermaid
flowchart LR
    R[Radarr / Sonarr<br/>Missing + Tag Opt-In] -->|Wanted / Missing API| SB[SoulBridge<br/>bridge.py]
    SB -->|Search + Rank + Enqueue| S[slskd<br/>Soulseek Network]
    S -->|Completed Downloads| D[(Shared Download Folder)]
    SB -->|ManualImport API| R
    R -->|Copy or Move| L[(Media Library)]
```

## Key Features

| Capability | How SoulBridge Handles It |
| --- | --- |
| **Season Packs + Episode Fallback** | Searches full season folders first when 2+ episodes are missing; waits until every file finishes (`Queued, Locally` included), imports in one `ManualImport` batch, and falls back to single episodes if needed. |
| **Audio Preference Ranking** | Ranks non-English releases automatically: `Dual / Multi-Audio` > `Original Language` > `Untagged` > `English / Dubbed`, then resolution (`1080p` > `720p` > `4K`), queue length, and peer speed. |
| **Closed-Default Safety** | Does nothing until you opt in with `TAG_OPT_IN` (default `soulseek`) and/or `ALLOWLIST_IDS` (`movie:<id>`, `episode:<id>`, `season:<sid>:<num>`, `series:<sid>`). |
| **Dry-Run & `--explain` CLI** | Read-only diagnostic mode (`python3 bridge.py --explain`) shows every accepted/rejected file reason (`locked`, `no free upload slot`, `queue too long`, `bad word`, `size out of range`) without queuing anything. |
| **Crash-Safe & Fail-Closed** | Persists `enqueuing` state before `POST`, adopts existing transfers after timeouts, protects corrupt `state.json`, respects `SEARCHES_PER_HOUR`, and blocks downloads if disk space fails `MIN_FREE_GB` or cannot be verified. |
| **Zero Dependencies** | Pure Python 3.8+ standard library — runs identically in Docker or natively on **Windows, macOS, and Linux**. |

---

## Requirements

* **Radarr** v3+ and/or **Sonarr** v3+
* **slskd** (`0.26+` recommended) logged in to Soulseek with an API key
* Shared download directory visible to both `slskd` (`SLSKD_DOWNLOAD_PREFIX`) and Radarr/Sonarr (`ARR_DOWNLOAD_PREFIX`)
* **Docker & Docker Compose** *(Option A)* **or** **Python 3.8+** *(Option B)*

---

## Quick Start

### Option A — Docker Compose (Recommended)

```bash
git clone https://github.com/ange1martin3z/SoulBridge.git
cd SoulBridge
cp .env.example .env
# Edit .env with your Radarr, Sonarr, and slskd URLs and API keys
docker compose up -d --build
```

### Option B — Native Python (Windows / macOS / Linux)

No `pip install` required:

```bash
git clone https://github.com/ange1martin3z/SoulBridge.git
cd SoulBridge
cp .env.example .env
# Set RADARR_URL=http://localhost:7878, SONARR_URL=http://localhost:8989, SLSKD_URL=http://localhost:5030
# Set SLSKD_DOWNLOAD_PREFIX and ARR_DOWNLOAD_PREFIX to your local paths
python3 bridge.py --explain
python3 bridge.py
```

---

## Diagnostic Mode (`--explain`)

Preview exactly how SoulBridge scores and filters results before downloading anything—like having a detective tell you *"skip this one, the peer's upload queue is longer than Monday morning rush hour"*:

```bash
docker exec -e ALLOWLIST_IDS=movie:5 -e TAG_OPT_IN= soulbridge python3 bridge.py --explain
```

```text
[EXPLAIN SEARCH] movie:5 query='The Wind Rises 2013' -> peers=108, video_results=100, accepted=5
[EXPLAIN PICK #1] user=denali84 size=1376.4MB q=0 speed=2.01MB/s path=...Dual.Audio.10bits.x265.mkv
[EXPLAIN SUMMARY] total_rejected=59 | reasons={'no free upload slot': 23, "bad word 'extras'": 2, 'locked': 3, ...}
```

---

## Recommended Workflow (Soulseek Before Prowlarr)

1. Create a tag named `soulseek` in Radarr and Sonarr.
2. When adding a movie or series you want from Soulseek first, assign the **`soulseek`** tag and **uncheck** *"Start search on add"* so Prowlarr doesn't grab a torrent immediately.
3. SoulBridge checks missing monitored items every `POLL_SECONDS` (default `600s`).
4. If Soulseek has no match after retries, trigger a normal manual/interactive search in Radarr/Sonarr via Prowlarr.

> **Emergency pause:** create a `PAUSE` file in your data directory (`touch data/PAUSE` or `docker exec soulbridge touch /data/PAUSE`) to pause cycles and `--explain` without restarting.

---

## Configuration (`.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `DRY_RUN` | `true` | Preview matches without queuing or importing |
| `TAG_OPT_IN` | `soulseek` | Required Radarr/Sonarr tag label (empty disables tag filter) |
| `ALLOWLIST_IDS` | *(empty)* | Optional ID filter (`movie:5,episode:10,season:77:1,series:77`) |
| `IMPORT_MODE` | `Move` | `Move` (cleans download folder) or `Copy` (keeps source for sharing) |
| `RADARR_URL` / `RADARR_API_KEY` | `http://radarr:7878` | Radarr endpoint and API key |
| `SONARR_URL` / `SONARR_API_KEY` | `http://sonarr:8989` | Sonarr endpoint and API key |
| `SLSKD_URL` / `SLSKD_API_KEY` | `http://slskd:5030` | `slskd` endpoint and API key |
| `SLSKD_DOWNLOAD_PREFIX` | `/downloads` | Download root as seen by `slskd` |
| `ARR_DOWNLOAD_PREFIX` | `/downloads/slskd` | Same folder as seen by Radarr/Sonarr |
| `DISKSPACE_PREFIXES` | *(auto)* | Optional comma-separated prefixes for Radarr diskspace check |
| `MIN_FREE_GB` | `200` | Minimum free disk space (GB) required after download (fail-closed) |
| `MIN_MOVIE_MB` / `MAX_MOVIE_MB` | `350` / `6000` | Allowed movie file size range (MB) |
| `MIN_EPISODE_MB` / `MAX_EPISODE_MB` | `80` / `3000` | Allowed episode file size range (MB) |
| `MAX_QUEUE_LEN` | `15` | Skip peers with upload queue longer than this |
| `SEARCHES_PER_HOUR` | `20` | Sliding-window search cap per hour |
| `MAX_ITEMS_PER_CYCLE` | `5` | Max missing items processed per cycle |
| `MAX_ACTIVE_DOWNLOADS` | `2` | Max concurrent active downloads |
| `EXTRA_BAD_WORDS` | *(empty)* | Comma-separated extra keywords to reject (e.g. `dubbed,cam`) |

---

## Testing

```bash
python3 -m py_compile bridge.py test_bridge.py
python3 -m unittest test_bridge -v
```

## Support the Project

SoulBridge is free and open source. If it saves you time, you can support ongoing development via [GitHub Sponsors](https://github.com/sponsors/ange1martin3z) or [Buy Me a Coffee](https://buymeacoffee.com/ange1martin3z).

Not able to donate? You can still help a lot by:

* ⭐ Starring the repository
* 🐛 Opening an [Issue](https://github.com/ange1martin3z/SoulBridge/issues) to report a bug or request a feature
* 🔧 Sending a [Pull Request](https://github.com/ange1martin3z/SoulBridge/pulls) — contributions are welcome
* 📣 Sharing it with anyone running an `*arr` stack

## License

[MIT](LICENSE)
