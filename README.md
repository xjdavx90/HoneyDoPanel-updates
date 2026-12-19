# Honey Do panel updates

Firmware releases for the Honey Do home maintenance tracker.

Supported hardware:

- ELECROW CrowPanel 5.79-inch: `HoneyDoPanel-firmware.bin`
- LILYGO T5 4.7-inch ESP32-S3, Screen-4.7-S3 V2.4: `HoneyDoPanel-T5-firmware.bin`

These files are specific to the listed boards. Other T5 models, including the Pro, need their own firmware.

For a panel that already supports GitHub updates, open its browser app and choose **Settings → Advanced device maintenance → Firmware update**. Set the source to `xjdavx90/HoneyDoPanel-updates`, then choose **Check for updates**. Review the release notes before installing and keep USB power connected until startup verification finishes.

For an older installation, download the matching `.bin` from [the latest release](https://github.com/xjdavx90/HoneyDoPanel-updates/releases/latest) and use the panel's manual firmware file picker once. Do not upload either board's firmware to a different model.

Updates retain house records, settings and SD-card files. Keep a current complete house backup before updating. Household records, photographs, backups and Wi-Fi passwords do not belong in this public repository.

## Publishing an update

Prepare and validate both hardware builds with a new firmware version. Copy the four files produced by `prepare_github_release.py` into this repository's `release/` folder, then commit all four together to `main`.

The **Publish verified firmware** workflow checks the triggering commit, board identities, sizes and hashes. It uploads a draft, verifies every downloaded asset, and only then publishes the stable release as latest. Failed checks preserve the draft and never replace an existing published version. Use a new version for changed firmware.

Recipients only need **Check for updates** in their panel's browser app. They do not need a GitHub account.
