# nrk-lib

A small web page for your home server that downloads series, films and specials
from [NRK TV](https://tv.nrk.no) straight into your media library (Jellyfin, Plex,
Emby, Kodi…), named so the media server recognises them.

- Search NRK, or paste a `tv.nrk.no` link
- Pick the library (e.g. *TV shows* or *Kids – TV shows*), the seasons and the quality
- **Follow** a series: every morning, new episodes are downloaded automatically
- Norwegian subtitles, cover art and episode titles included
- Never downloads the same episode twice
- Optional phone alerts ([ntfy](https://ntfy.sh)) and instant Jellyfin scans

Downloading is done by [yt-dlp](https://github.com/yt-dlp/yt-dlp); nrk-lib is the
web page and library logic around it.

> **For private use only.** Only download what you are allowed to watch, for your
> own household. Many NRK programs can only be streamed from Norway, so nrk-lib
> needs a Norwegian internet connection for those.

## Install (Docker)

You need a computer with [Docker](https://docs.docker.com/engine/install/) that is always on
(a home server, NAS, Raspberry Pi 4/5 or a normal PC). The image works on both normal
PCs (x86-64) and Raspberry Pis (ARM64).

1. Make a folder with an empty `config` folder inside, and save
   [`docker-compose.example.yml`](docker-compose.example.yml) in it as `docker-compose.yml`:
   ```sh
   mkdir -p nrk-lib/config && cd nrk-lib
   curl -o docker-compose.yml https://raw.githubusercontent.com/erikkgarcia/nrk-lib/main/docker-compose.example.yml
   ```
   Create `config` yourself: otherwise Docker may make it owned by root, and nrk-lib
   can't save its settings.
2. Edit the `volumes:` lines: on the **left** side of each `:`, put your own library
   folders. Delete the lines you don't need (only mounted folders appear on the page).
   Use folders that already exist. If `id` doesn't show `uid=1000` and `gid=1000`, change
   the `user:` line to your numbers; that user must be able to write to the folders.
3. Start it:
   ```sh
   docker compose up -d
   ```
4. Open `http://<your-server>:8097` in a browser.

The first time you download a show, nrk-lib creates the show folder in the library.
If your media server doesn't show it after a while, run a library scan there.

### Update

```sh
docker compose pull && docker compose up -d
```

The version you're running is shown at the bottom of the page. See
[CHANGELOG.md](CHANGELOG.md) or [Releases](../../releases) for what changed.

### Versions: which image tag to use

| Tag in `image:` | What you get |
|---|---|
| `ghcr.io/erikkgarcia/nrk-lib:latest` | Newest version. Recommended. |
| `…:1` | Newest 1.x version: new features and fixes, but never a change that needs you to edit your setup (that would be 2.0). |
| `…:1.0` | Stays on version 1.0, still with the weekly yt-dlp update. Good if you want to stay on a version you know works. |
| `…:1.0.0` | Exactly that build, never changed. yt-dlp can get old, so NRK downloads may stop working after a while. |
| `…:edge` | Newest unfinished code. For testing only. |

`latest`, `1` and `1.0` are rebuilt every Monday with the newest yt-dlp, so they
keep working when NRK changes something. If an update misbehaves, go back by
setting the previous version (e.g. `:1.0`) and running the update command again.
To update automatically you can use [Watchtower](https://containrrr.dev/watchtower/).

## Settings

All settings are environment variables in `docker-compose.yml`. All are optional.

| Setting | What it does | Default |
|---|---|---|
| `PASSWORD` | Ask for a password in the browser (any user name) | off |
| `FOLLOW_CHECK_HOUR` | Hour of the day when followed shows are checked | `7` |
| `TZ` | Time zone, e.g. `Europe/Oslo` | UTC |
| `SHOWS_NAME`, `KIDS_SHOWS_NAME`, `MOVIES_NAME`, `KIDS_MOVIES_NAME` | Button names for the libraries | *TV shows*, *Kids – TV shows*, *Movies*, *Kids – Movies* |
| `SHOWS_DIR`, `KIDS_SHOWS_DIR`, `MOVIES_DIR`, `KIDS_MOVIES_DIR` | Folder **inside the container** for each library | `/shows`, `/kids-shows`, `/movies`, `/kids-movies` |
| `NTFY_URL` | ntfy topic for phone alerts, e.g. `https://ntfy.sh/long-random-name` | off |
| `NTFY_TOKEN` | Access token, if your ntfy topic needs one | — |
| `PUBLIC_URL` | Address of this page, shown in alerts | — |
| `JELLYFIN_URL` | Jellyfin address, as seen from the nrk-lib container | `http://jellyfin:8096` |
| `JELLYFIN_API_KEY` | Turns on instant scans (Jellyfin → Dashboard → API Keys) | off |
| `SHOWS_JELLYFIN_PATH` etc. | Only if Jellyfin sees the library at another path than nrk-lib does | same as `*_DIR` |
| `PORT` | Port inside the container | `8097` |

Films go to the kids library automatically when NRK files them under *Barn*.

### Where things are saved

```
TV shows/
  Bluey/
    poster.jpg, background.jpg
    Season 01/
      Bluey - S01E041 - Mor og far.mp4   (+ .jpg cover, .nb-ttv.vtt subtitles)
Movies/
  Title - Subtitle (2025)/
    Title - Subtitle (2025).mp4, poster.jpg, backdrop.jpg, movie.nfo
```

Each library also gets a hidden `.nrk-downloaded.txt` (the list of what's already
downloaded: don't delete it) and, while downloading, a hidden `.nrk-lib-tmp` folder.
Films get a locked `movie.nfo` with NRK's Norwegian title and description; delete it
if you'd rather have your media server's own match.

Only series with seasons and episodes are supported (not news or daily programs).
NRK episodes can expire and come back later; followed shows pick them up again.

## Security

nrk-lib is made for a home network.

- **Don't open it to the internet** (no port forwarding on the router). Use it at home,
  or from outside through a VPN such as [Tailscale](https://tailscale.com) or WireGuard.
- Anyone who can open the page can start downloads and change followed shows. Set
  `PASSWORD` if others share your network. The password is sent like a normal web
  login without HTTPS, so it is a lock for the home network, not for the internet.
- Other web sites cannot send commands to nrk-lib through your browser: commands must
  come from nrk-lib's own page.
- It runs as an ordinary user (not root), can only write to the folders you mount,
  and only talks to NRK (plus Jellyfin/ntfy if you set them up).

Found a security problem? Please open a
[GitHub security advisory](../../security/advisories/new) instead of a public issue.

## See also

Other NRK download tools (command line, not related to this project):
[nrkdl](https://github.com/jenslys/nrkdl), [nrk-download](https://github.com/marhoy/nrk-download).

## License

[MIT](LICENSE)
