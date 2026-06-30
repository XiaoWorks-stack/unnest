# Unnest

A self-hosted, web-based **batch archive extractor** built for NAS and home servers. Browse a directory in your browser, tick the archives you want, and extract them all at once — with a saved password book, automatic password trying, optional delete-after-extract, and smart folder unnesting.

The name comes from its signature feature: **un-nesting** redundant wrapper folders (`A/B/file` → `B/file`).

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.12-blue)
![Docker](https://img.shields.io/badge/docker-ready-2496ED)

> **Language note:** the web UI is currently in Chinese. The application logic is language-independent; UI translation contributions are welcome (see [Contributing](#contributing)).

---

## Screenshots

<!-- Replace these with real screenshots after deploying -->
<!-- ![File browser](docs/screenshot-browser.png) -->
<!-- ![Extract options](docs/screenshot-options.png) -->

*(Add screenshots here.)*

---

## Features

| Feature | Description |
|---------|-------------|
| **Batch extraction** | Select multiple archives and extract them in one queued job, with live progress and a per-file success/failure log. |
| **Many formats** | `7z` `zip` `rar` (incl. RAR5) `tar` `tar.gz` `tar.bz2` `tar.xz` `gz` `bz2` `xz` `tgz` and more, powered by the modern `7z` (7-Zip 23.x) binary. |
| **Delete after extract** | Optionally delete each archive **after it extracts successfully** (failures are kept so you can investigate). |
| **Single password** | Apply one password to the whole batch. |
| **Password book** | Save your frequently used passwords (persisted to disk) and pick one before extracting. |
| **Auto-decrypt** | Automatically tries each password in the book. Once one works, it's reused first for subsequent archives; if it fails on a later file, the book is searched again and the new match becomes the preferred password. |
| **Smart extract** | If an archive contains a single top-level file/folder, no wrapper folder is created; if it has multiple top-level entries, a folder named after the archive is created. Decided per-archive. |
| **Directory unnesting** | Collapses chains of single-child folders. `A.zip` → `A/B/(C.txt, D.txt)` becomes just `B/(C.txt, D.txt)`. Enabling this auto-enables Smart extract. |

---

## Quick start (Docker Compose)

```bash
git clone https://github.com/YOUR_USERNAME/unnest.git
cd unnest

# Point the data volume at the directory you want to extract archives in.
# Edit docker-compose.yml: change the left side of "- ./data:/data".

# Create the persistent config dir with the right ownership (see note below).
mkdir -p config data

docker compose up -d --build
```

Then open `http://<server-ip>:8000` in your browser.

### File ownership (important)

The container runs as `user: "1000:1000"` by default so that extracted files are owned by your user rather than root. Match this to the owner of your data directory. On most NAS systems the primary admin is `1000:1000`; check with `id <username>`.

Make sure the mounted directories are writable by that user before first run:

```bash
chown -R 1000:1000 config data
```

If you don't care about ownership, comment out the `user:` line in `docker-compose.yml` to run as root.

---

## Quick start (plain Docker)

```bash
docker build -t unnest .

docker run -d \
  --name unnest \
  -p 8000:8000 \
  -v /path/to/your/archives:/data \
  -v /path/to/config:/config \
  --user 1000:1000 \
  --restart unless-stopped \
  unnest
```

---

## Usage

1. **Browse** to the folder containing your archives. Tick the ones you want (or "select all archives").
2. **Set options** under *Extract Options*: output location, extract behavior, and password mode.
3. Click **Start**. Progress and results appear below.

### Output location
- **Same folder** — extract next to each archive.
- **Custom directory** — extract everything under one directory (relative to the mounted root).

### Password modes
- **None** — for unencrypted archives.
- **Single password** — one password for the whole batch.
- **From password book** — pick one saved password.
- **Auto-decrypt** — best for a batch with mixed passwords. Each password is validated with `7z`'s test mode (so a wrong password never hangs the process). The first working password is preferred for following files; when it stops working, the book is searched again.

### Smart extract (per archive)
- **Off** (default): every archive gets its own folder named after it.
- **On**:
  - one top-level file → extracted directly, no wrapper folder
  - one top-level folder → that folder is placed directly
  - multiple top-level entries → a folder named after the archive wraps them

### Directory unnesting (per archive)
Smart extract only handles the outermost layer. **Unnesting** follows a chain of "single folder containing a single entry" all the way down, removing every redundant shell until it hits a branch (a level with multiple entries) or a terminal file.

- `A/B/(C.txt, D.txt)` → `B/(C.txt, D.txt)` (the empty-purpose `A` is removed)
- `X/Y/Z/file.txt` (single chain) → `file.txt`
- `P/Q/(R/, S.txt)` → `Q/(R/, S.txt)` (stops at the branch, structure preserved)

Enabling unnesting auto-enables Smart extract (the shell removal needs it; otherwise the result would be re-wrapped).

---

## Configuration

| Env var | Default | Description |
|---------|---------|-------------|
| `DATA_ROOT` | `/data` | Root directory to browse/extract within. All paths are sandboxed here. |
| `CONFIG_DIR` | `/config` | Where the password book (`passwords.json`) is stored. |

- **Change the port:** edit the host side of the `ports` mapping, e.g. `"8080:8000"`.
- **Large archives:** the per-archive extraction timeout is 1 hour; adjust `timeout=3600` in `app.py` if needed.

---

## How it works

A small Flask backend shells out to the `7z` binary for extraction. Smart extract and unnesting work by extracting into a hidden temp directory first, inspecting the top-level layout, collapsing single-child chains if requested, then moving the result to its final location — so no intermediate state ever leaks into your folders. The password book is a JSON file in `CONFIG_DIR`.

```
unnest/
├── app.py               # Flask backend + extraction logic
├── templates/
│   └── index.html       # Single-page web UI
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── LICENSE
└── README.md
```

---

## Security notes

- All file paths are sandboxed within `DATA_ROOT`; directory traversal (`../`) is rejected.
- **There is no authentication.** Run this only on a trusted network. If you need to expose it publicly, put it behind a reverse proxy with authentication.
- The password book is stored **in plaintext** at `CONFIG_DIR/passwords.json`. Protect that directory accordingly, and keep it out of version control (already in `.gitignore`).

---

## Contributing

Issues and PRs welcome. Particularly useful:
- **UI internationalization** (the interface is currently Chinese-only).
- Additional archive formats or extraction edge cases.
- Screenshots for this README.

---

## License

[MIT](LICENSE)
