"""Publish only the four validated release/ assets using the runner GITHUB_TOKEN."""
from pathlib import Path
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

REPOSITORY = "xjdavx90/HoneyDoPanel-updates"
BOARDS = {"crowpanel-579": "HoneyDoPanel-firmware.bin", "lilygo-t5-s3-v24": "HoneyDoPanel-T5-firmware.bin"}
MANIFEST, SUMS = "honeydo-update.json", "SHA256SUMS.txt"
FILES = set(BOARDS.values()) | {MANIFEST, SUMS}
MAX_FIRMWARE = 3 * 1024 * 1024
VERSION = r"([0-9]{4})\.([0-9]{2})\.([0-9]{2})-r([1-9][0-9]{0,8})"
ROOT = Path(__file__).resolve().parents[2]


class PublishError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise PublishError(message)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def validate(folder):
    folder = Path(folder)
    require(folder.is_dir() and not folder.is_symlink(), "Use a regular release directory")
    require({p.name for p in folder.iterdir()} == FILES, "release/ must contain exactly the four approved firmware assets")
    payloads = {}
    for name in sorted(FILES):
        path = folder / name
        limit = MAX_FIRMWARE if name in BOARDS.values() else 16384 if name == MANIFEST else 1024
        require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= limit, "Invalid size or file type: " + name)
        payloads[name] = path.read_bytes()
        require(len(payloads[name]) <= limit, "Release input changed size: " + name)
    try:
        manifest = json.loads(payloads[MANIFEST].decode("utf-8"), object_pairs_hook=unique_keys)
        sums = payloads[SUMS].decode("ascii").splitlines()
    except (ValueError, UnicodeError) as error:
        raise PublishError("Invalid release manifest or checksum encoding") from error
    require(isinstance(manifest, dict) and set(manifest) == {"format", "schema", "version", "notes", "boards"}, "Unexpected manifest fields")
    require(manifest["format"] == "HoneyDoPanelUpdate" and type(manifest["schema"]) is int and manifest["schema"] == 1, "Unsupported manifest schema")
    version = manifest["version"]
    match = re.fullmatch(VERSION, version) if isinstance(version, str) else None
    require(match is not None, "Use a YYYY.MM.DD-rN firmware version")
    try:
        datetime.date(*map(int, match.groups()[:3]))
    except ValueError as error:
        raise PublishError("Invalid release calendar date") from error
    require(isinstance(manifest["notes"], str) and "\0" not in manifest["notes"] and len(manifest["notes"].encode("utf-8")) <= 8192, "Invalid release notes")
    require(isinstance(manifest["boards"], dict) and set(manifest["boards"]) == set(BOARDS), "Both supported board targets are required")
    builds = []
    for target, filename in BOARDS.items():
        board = manifest["boards"][target]
        require(isinstance(board, dict) and set(board) == {"file", "bytes", "sha256", "buildId", "recordsSchema", "completeBackupVersion"}, "Unexpected board manifest fields")
        data = payloads[filename]
        require(board["file"] == filename and type(board["bytes"]) is int and board["bytes"] == len(data) and 288 <= len(data) <= MAX_FIRMWARE, "Firmware name/size differs from its target: " + target)
        require(board["sha256"] == sha256(data), "Firmware checksum mismatch: " + target)
        require(all(type(board[key]) is int and board[key] == 1 for key in ("recordsSchema", "completeBackupVersion")), "Unsupported records/backup schema")
        suffix = "." + target if target == "lilygo-t5-s3-v24" else ""
        build = board["buildId"]
        require(isinstance(build, str) and re.fullmatch(re.escape(version) + r"\+[a-f0-9]{12}" + re.escape(suffix), build), "Invalid board build identity")
        require(data[0] == 0xE9 and ("HONEYDO_BOARD:" + target + ":END").encode() in data and build.encode() in data, "Firmware embedded identity mismatch: " + target)
        require(all(("HONEYDO_BOARD:" + other + ":END").encode() not in data for other in BOARDS if other != target), "Mixed firmware board identities")
        builds.append(build.removesuffix(suffix) if suffix else build)
    require(len(set(builds)) == 1, "The two board builds must share the same source identity")
    expected = {name: sha256(data) for name, data in payloads.items() if name != SUMS}
    parsed = {}
    for line in sums:
        match = re.fullmatch(r"([a-f0-9]{64})  ([A-Za-z0-9._-]+)", line)
        require(match is not None and match[2] not in parsed, "Invalid or duplicate SHA256SUMS entry")
        parsed[match[2]] = match[1]
    require(parsed == expected, "SHA256SUMS must match both binaries and the update manifest exactly")
    return manifest, payloads


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout


def bind_commit(commit, payloads):
    require(re.fullmatch(r"[a-f0-9]{40}", commit or ""), "Invalid triggering commit")
    require(git("rev-parse", "HEAD").decode().strip() == commit, "Checkout must be the exact triggering commit")
    tree = git("ls-tree", "-r", commit, "--", "release").decode().splitlines()
    require(len(tree) == 4, "The triggering commit must contain only the four release files")
    for line in tree:
        entry, path = line.split("\t", 1)
        require(entry.startswith("100644 blob ") and path in {"release/" + name for name in FILES}, "Unapproved release tree entry")
    for name, data in payloads.items():
        require(git("show", commit + ":release/" + name) == data, "Working release input differs from the triggering commit: " + name)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GitHub:
    def __init__(self, token):
        self.token = token
        self.base = "/repos/" + REPOSITORY
        self.opener = urllib.request.build_opener(NoRedirect)

    def request(self, method, url, data=None, content_type="application/json", binary=False, limit=2 * 1024 * 1024, authenticated=True):
        parsed = urllib.parse.urlsplit(url)
        allowed = {"api.github.com", "uploads.github.com"} if authenticated else {"release-assets.githubusercontent.com", "objects.githubusercontent.com"}
        require(parsed.scheme == "https" and parsed.hostname in allowed and parsed.port in (None, 443) and not parsed.username and not parsed.password, "Unexpected GitHub endpoint")
        headers = {"Accept": "application/octet-stream" if binary else "application/vnd.github+json", "User-Agent": "HoneyDoPanel-release-publisher", "X-GitHub-Api-Version": "2026-03-10"}
        if authenticated:
            headers["Authorization"] = "Bearer " + self.token
        if data is not None:
            headers["Content-Type"] = content_type
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=60) as response:
                value = response.read(limit + 1)
            require(len(value) <= limit, "GitHub response exceeds its expected size")
            return value if binary else json.loads(value)
        except urllib.error.HTTPError as error:
            if binary and authenticated and error.code == 302:
                # Never forward the runner token to a signed asset/CDN URL.
                return self.request("GET", error.headers.get("Location", ""), binary=True, limit=limit, authenticated=False)
            raise PublishError("GitHub API " + method + " returned HTTP " + str(error.code) + "; no automatic write retry was sent") from None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError):
            raise PublishError("GitHub response could not be verified; rerun this workflow to inspect the existing draft") from None

    def json(self, method, path, body=None):
        return self.request(method, "https://api.github.com" + self.base + path, None if body is None else json.dumps(body).encode())

    def upload(self, url, name, data):
        return self.request("POST", url + "?name=" + urllib.parse.quote(name, safe=""), data, "application/octet-stream")

    def download(self, asset_id, limit):
        return self.request("GET", "https://api.github.com" + self.base + "/releases/assets/" + str(asset_id), binary=True, limit=limit)


def release_assets(api, release_id):
    assets = api.json("GET", "/releases/" + str(release_id) + "/assets?per_page=100")
    require(isinstance(assets, list) and len(assets) <= 4, "Unexpected release asset count")
    require(all(isinstance(asset, dict) and asset.get("name") in FILES for asset in assets), "Unapproved release asset")
    require(len({asset["name"] for asset in assets}) == len(assets), "Duplicate release asset names")
    return {asset["name"]: asset for asset in assets}


def verify_asset(api, asset, data):
    require(type(asset.get("id")) is int and asset["id"] > 0 and asset.get("state") == "uploaded" and asset.get("size") == len(data), "Release asset is incomplete")
    require(asset.get("digest") in (None, "sha256:" + sha256(data)), "GitHub asset digest differs from verified input")
    require(api.download(asset["id"], len(data)) == data, "Downloaded release asset differs from verified input")


def tag_commit(api, tag):
    # The matching-refs endpoint returns [] rather than an expected HTTP 404.
    values = api.json("GET", "/git/matching-refs/tags/" + tag)
    require(isinstance(values, list), "Invalid tag response")
    values = [value for value in values if value.get("ref") == "refs/tags/" + tag]
    require(len(values) <= 1, "Ambiguous release tag")
    if not values:
        return None
    value = values[0]["object"]
    for _ in range(5):
        if value.get("type") == "commit":
            return value.get("sha")
        require(value.get("type") == "tag" and re.fullmatch(r"[a-f0-9]{40}", value.get("sha", "")), "Invalid release tag object")
        value = api.json("GET", "/git/tags/" + value["sha"])["object"]
    raise PublishError("Release tag is too deeply nested")


def publish(api, manifest, payloads, commit):
    tag = "v" + manifest["version"]
    body = manifest["notes"] + "\n\nPublication commit: `" + commit + "`"
    release, newest = None, None
    for page in range(1, 11):
        values = api.json("GET", "/releases?per_page=100&page=" + str(page))
        require(isinstance(values, list), "Invalid release listing")
        for item in values:
            prior = re.fullmatch("v" + VERSION, item.get("tag_name", ""))
            if prior and item.get("draft") is False and item.get("prerelease") is False:
                number = tuple(map(int, prior.groups()))
                newest = number if newest is None else max(newest, number)
        matches = [item for item in values if item.get("tag_name") == tag]
        require(len(matches) <= 1 and not (matches and release), "Duplicate release versions")
        if matches:
            release = matches[0]
        if len(values) < 100:
            break
    else:
        raise PublishError("Release history exceeds the bounded publication scan")
    existing_tag = tag_commit(api, tag)
    require(existing_tag in (None, commit), "Version tag already points to a different commit; choose a new version")
    if release:
        require(type(release.get("id")) is int and release["id"] > 0 and type(release.get("draft")) is bool and release.get("prerelease") is False, "Invalid stable release")
        require(release.get("target_commitish") == commit and release.get("name") == tag and release.get("body") == body, "Existing release is bound to different inputs; choose a new version")
        assets = release_assets(api, release["id"])
        for name, asset in assets.items():
            verify_asset(api, asset, payloads[name])
        if not release["draft"]:
            require(set(assets) == FILES and existing_tag == commit, "Published release is incomplete; it will never be overwritten")
            return "Already published with identical verified assets: " + tag
    number = tuple(map(int, re.fullmatch(VERSION, manifest["version"]).groups()))
    require(newest is None or number > newest, "A newer stable release already exists; choose a higher version")
    # Do not let an older queued run supersede a newer main-branch release.
    require(api.json("GET", "/git/ref/heads/main").get("object", {}).get("sha") == commit, "main advanced; publish its newer triggering commit instead")
    if not release:
        release = api.json("POST", "/releases", {"tag_name": tag, "target_commitish": commit, "name": tag, "body": body, "draft": True, "prerelease": False, "make_latest": "false"})
    require(type(release.get("id")) is int and release["id"] > 0 and release.get("draft") is True and release.get("prerelease") is False and release.get("tag_name") == tag and release.get("target_commitish") == commit and release.get("name") == tag and release.get("body") == body, "A verified draft was not created")
    rid = release["id"]
    expected_url = "https://uploads.github.com/repos/" + REPOSITORY + "/releases/" + str(rid) + "/assets"
    require(release.get("upload_url") == expected_url + "{?name,label}", "Unexpected draft upload endpoint")
    assets = release_assets(api, rid)
    for name, data in payloads.items():
        if name not in assets:
            api.upload(expected_url, name, data)
    assets = release_assets(api, rid)
    require(set(assets) == FILES, "The draft does not contain exactly four assets")
    for name, asset in assets.items():
        verify_asset(api, asset, payloads[name])
    if existing_tag is None:
        api.json("POST", "/git/refs", {"ref": "refs/tags/" + tag, "sha": commit})
    require(tag_commit(api, tag) == commit, "The release tag could not be verified")
    require(api.json("GET", "/git/ref/heads/main").get("object", {}).get("sha") == commit, "main advanced during publication; verified draft preserved")
    current = api.json("GET", "/releases/" + str(rid))
    require(current.get("draft") is True and current.get("tag_name") == tag and current.get("target_commitish") == commit, "Draft changed before publication")
    result = api.json("PATCH", "/releases/" + str(rid), {"draft": False, "prerelease": False, "make_latest": "true"})
    require(result.get("id") == rid and result.get("draft") is False and result.get("prerelease") is False and result.get("tag_name") == tag and result.get("target_commitish") == commit, "Publication response was not verified; inspect the release before rerunning")
    return "Published four verified firmware assets: " + tag


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--assets", type=Path, default=ROOT / "release", help="Alternate local inputs, verification only")
    args = parser.parse_args()
    try:
        manifest, payloads = validate(args.assets)
        if args.verify_only:
            print("Verified four firmware assets for v" + manifest["version"])
            return
        require(args.assets.resolve() == (ROOT / "release").resolve(), "Publication inputs must be the checkout release/ directory")
        require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_EVENT_NAME") == "push" and os.environ.get("GITHUB_REF") == "refs/heads/main" and os.environ.get("GITHUB_REPOSITORY") == REPOSITORY, "Publication is restricted to this repository's main push workflow")
        commit = os.environ.get("GITHUB_SHA", "")
        bind_commit(commit, payloads)
        token = os.environ.get("GITHUB_TOKEN", "")
        require(bool(token), "Runner GITHUB_TOKEN is unavailable; check workflow contents:write permission")
        print(publish(GitHub(token), manifest, payloads, commit))
    except (PublishError, OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        # Never include request headers, API bodies, signed CDN URLs or tokens.
        print("Publication stopped: " + (str(error) if isinstance(error, PublishError) else "input or response verification failed") + ". Any unpublished draft is preserved.", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
