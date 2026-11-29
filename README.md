# Steam Showcase Toolkit

Create GIFs and images for Steam showcases. Trim videos, adjust the framing, preview loops, and export GIFs within Steam's 5 MiB limit.

**[Download for Windows](https://github.com/WitchAtaraxia/Steam-Showcase-Toolkit/releases/latest)**

<img width="1070" height="1250" alt="image" src="https://github.com/user-attachments/assets/7c5e8be1-1187-4e22-95c7-d7b4e42f57cc" />

## Getting started

1. Install Python 3.10 or newer if you do not already have it.
2. Download and extract the Windows ZIP from [Releases](https://github.com/WitchAtaraxia/Steam-Showcase-Toolkit/releases/latest).
3. Run `SteamShowcaseToolkit.exe`. Keep the `runtime` folder beside it.

The launcher installs media dependencies on first use, which requires an internet connection. Media processing runs locally.

## Features

- Artwork Showcase: two synchronized GIF cuts.
- Workshop Showcase: five synchronized GIF cuts.
- Single GIF: 630px wide, with proportional or custom height.
- Guide exports, GIF optimization, and vertical collages.
- Trim, zoom, pan, fit, loop search, and optional smooth loop transitions.
- Video thumbnail timeline with draggable Start and End handles and a live preview.
- Tint color and strength controls beside the live preview.
- Drop GIFs, images, or videos anywhere on the Showcase page.
- Export batches to folders beside the tool, or download a ZIP.
- Automatic 5 MiB size limit for each output GIF.
- Correct proportions for videos with non-square pixels.
- Update notifications when a newer GitHub release is available.

GIF quality depends on the clip's dimensions, motion, duration, frame rate, and size limit. Shorter clips leave more room for color and detail.

Exports are saved in `Exports` beside the `runtime` folder, with a separate folder for each batch. The folder opens when the files are ready. Choose **Download ZIP instead** in Extra Options if you prefer a ZIP.

## Saved projects

Collage projects are saved in `%LOCALAPPDATA%\SteamShowcaseToolkit\projects`, so they remain available across versions. The toolkit also copies projects from older local installations without overwriting different saves.

## More from Witch

- [Ataraxia Reviews](https://store.steampowered.com/curator/44868341-Ataraxia-Reviews/) — game reviews on Steam.
- [Witch Steam Enhancer](https://chromewebstore.google.com/detail/witch-steam-enhancer/lapofldlccnjjcddngfkaedinbhcmnag) — browser tools for Steam uploads, profiles, and showcases.

## Third-party components

The Windows ZIP includes Gifsicle 1.95, its source archive, and its GPL license in the runtime/bin folder. Pillow and imageio-ffmpeg retain their upstream licenses. FFmpeg's license terms depend on the installed build.

## License

Copyright (C) 2026 Witch Ataraxia.

The Toolkit's original application source is licensed under the [GNU General Public License, version 3 only](LICENSE) (GPL-3.0-only). This covers the Python backend, browser interface, batch startup script, and tests, including copies of that code in the Windows ZIP. The license file includes the warranty disclaimer.

Branding, trademarks, and user-supplied media remain subject to their owners' terms. The legacy Go launcher's source and licensing provenance are still being checked. The application can also be started directly with runtime/start_windows.bat.
