"""Offline publication tests: synthetic firmware, fake API, temporary local Git."""
from pathlib import Path
import copy
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error

sys.dont_write_bytecode = True

spec = importlib.util.spec_from_file_location("publisher", Path(__file__).with_name("publish.py"))
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)
COMMIT = "1" * 40


def fixture(folder):
    folder.mkdir(parents=True, exist_ok=True)
    version = "2026.12.19-r33"
    manifest = {"format": "HoneyDoPanelUpdate", "schema": 1, "version": version, "notes": "Verified firmware update.", "boards": {}}
    for target, name in p.BOARDS.items():
        build = version + "+abcdef123456" + ("." + target if target.startswith("lilygo") else "")
        data = b"\xe9" + ("HONEYDO_BOARD:" + target + ":END\0" + build).encode() + b"\0" * 512
        (folder / name).write_bytes(data)
        manifest["boards"][target] = {"file": name, "bytes": len(data), "sha256": p.sha256(data), "buildId": build, "recordsSchema": 1, "completeBackupVersion": 1}
    save_manifest(folder, manifest)
    return manifest


def save_manifest(folder, manifest):
    (folder / p.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    checksums(folder)


def checksums(folder):
    (folder / p.SUMS).write_text("".join(p.sha256((folder / name).read_bytes()) + "  " + name + "\n" for name in sorted(p.FILES - {p.SUMS})), encoding="ascii")


class FakeAPI:
    def __init__(self):
        self.release = None
        self.history = []
        self.assets = {}
        self.tag = None
        self.head = COMMIT
        self.log = []
        self.fail_upload = None
        self.fail_publish = False
        self.download_corrupt = False

    def json(self, method, path, body=None):
        self.log.append((method, path, copy.deepcopy(body)))
        if path.startswith("/releases?per_page="):
            return copy.deepcopy(([self.release] if self.release else []) + self.history)
        if path.startswith("/git/matching-refs/tags/"):
            return [] if self.tag is None else [{"ref": "refs/tags/v2026.12.19-r33", "object": {"type": "commit", "sha": self.tag}}]
        if path == "/git/ref/heads/main":
            return {"object": {"type": "commit", "sha": self.head}}
        if path == "/releases" and method == "POST":
            self.release = {**body, "id": 12, "upload_url": "https://uploads.github.com/repos/" + p.REPOSITORY + "/releases/12/assets{?name,label}"}
            return copy.deepcopy(self.release)
        if path == "/releases/12/assets?per_page=100":
            return [{key: value for key, value in asset.items() if key != "content"} for asset in self.assets.values()]
        if path == "/git/refs" and method == "POST":
            self.tag = body["sha"]
            return {"object": {"type": "commit", "sha": self.tag}}
        if path == "/releases/12" and method == "GET":
            return copy.deepcopy(self.release)
        if path == "/releases/12" and method == "PATCH":
            if self.fail_publish:
                raise p.PublishError("Synthetic publication failure")
            assert set(self.assets) == p.FILES
            self.release.update(body)
            return copy.deepcopy(self.release)
        raise AssertionError((method, path))

    def upload(self, url, name, data):
        self.log.append(("UPLOAD", name, None))
        assert name not in self.assets
        if name == self.fail_upload:
            raise p.PublishError("Synthetic upload failure")
        self.assets[name] = {"id": len(self.assets) + 100, "name": name, "size": len(data), "state": "uploaded", "digest": "sha256:" + p.sha256(data), "content": data}
        return self.assets[name]

    def download(self, asset_id, limit):
        self.log.append(("DOWNLOAD", asset_id, None))
        data = next(asset["content"] for asset in self.assets.values() if asset["id"] == asset_id)
        assert len(data) == limit
        return data + b"corrupt" if self.download_corrupt else data

    def writes(self):
        return [entry for entry in self.log if entry[0] in {"POST", "PATCH", "UPLOAD", "DELETE"}]


class Validation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / "release"
        self.manifest = fixture(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def reject(self):
        with self.assertRaises(p.PublishError):
            p.validate(self.folder)

    def test_exact_four_and_checksum_all_inputs(self):
        manifest, files = p.validate(self.folder)
        self.assertEqual(set(files), p.FILES)
        self.assertEqual(manifest["version"], "2026.12.19-r33")
        (self.folder / "house-backup.json").write_text("private fixture")
        self.reject()
        (self.folder / "house-backup.json").unlink()
        name = next(iter(p.BOARDS.values()))
        data = (self.folder / name).read_bytes()
        (self.folder / name).write_bytes(data[:-1] + b"x")
        self.reject()

    def test_hash_list_requires_both_binaries_and_manifest_once(self):
        original = (self.folder / p.SUMS).read_text()
        for changed in [original + original.splitlines()[0] + "\n", "\n".join(original.splitlines()[:2]), original.replace("honeydo-update.json", "../house.json")]:
            with self.subTest(changed=changed):
                (self.folder / p.SUMS).write_text(changed)
                self.reject()

    def test_manifest_schemas_names_ids_and_versions(self):
        changes = [lambda m: m.update(schema=True), lambda m: m.update(version="2026.02.31-r1"), lambda m: m.update(version="../unsafe"), lambda m: m.update(privateHouse={"owner":"fixture"}), lambda m: m["boards"].pop("lilygo-t5-s3-v24"), lambda m: m["boards"]["crowpanel-579"].update(file="HoneyDoPanel-T5-firmware.bin"), lambda m: m["boards"]["crowpanel-579"].update(recordsSchema=2), lambda m: m["boards"]["crowpanel-579"].update(buildId="2026.12.19-r33+abcdef123456-dirty")]
        for change in changes:
            with self.subTest(change=change):
                manifest = copy.deepcopy(self.manifest)
                change(manifest)
                save_manifest(self.folder, manifest)
                self.reject()

    def test_board_swap_and_maximum_size(self):
        crow, t5 = p.BOARDS.values()
        (self.folder / crow).write_bytes((self.folder / t5).read_bytes())
        checksums(self.folder)
        self.reject()
        fixture(self.folder)
        (self.folder / crow).write_bytes(b"\xe9" + bytes(p.MAX_FIRMWARE))
        self.reject()

    def test_duplicate_json_and_directory_rejected(self):
        text = (self.folder / p.MANIFEST).read_text()
        (self.folder / p.MANIFEST).write_text(text[:-1] + ',"schema":1}')
        checksums(self.folder)
        self.reject()
        fixture(self.folder)
        (self.folder / p.SUMS).unlink()
        (self.folder / p.SUMS).mkdir()
        self.reject()


class Publication(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / "release"
        fixture(self.folder)
        self.manifest, self.files = p.validate(self.folder)
        self.api = FakeAPI()

    def tearDown(self):
        self.temp.cleanup()

    def publish(self):
        return p.publish(self.api, self.manifest, self.files, COMMIT)

    def test_draft_upload_download_verify_then_publish_latest(self):
        self.assertIn("Published four", self.publish())
        writes = self.api.writes()
        self.assertTrue(writes[0][2]["draft"])
        self.assertEqual(writes[-1], ("PATCH", "/releases/12", {"draft":False,"prerelease":False,"make_latest":"true"}))
        self.assertEqual(sum(item[0] == "DOWNLOAD" for item in self.api.log), 4)
        self.assertEqual(set(self.api.assets), p.FILES)
        self.assertFalse(any(item[0] == "DELETE" for item in self.api.log))

    def test_failed_upload_preserves_draft_and_retry_reuses_exact_assets(self):
        self.api.fail_upload = p.MANIFEST
        with self.assertRaises(p.PublishError):
            self.publish()
        self.assertTrue(self.api.release["draft"])
        existing = set(self.api.assets)
        self.assertTrue(existing)
        self.api.fail_upload = None
        self.api.log.clear()
        self.publish()
        self.assertFalse(any(item[0] == "UPLOAD" and item[1] in existing for item in self.api.log))
        self.assertFalse(self.api.release["draft"])

    def test_published_identical_is_read_only_even_after_main_advances(self):
        self.publish()
        self.api.head = "2" * 40
        self.api.log.clear()
        self.assertIn("Already published", self.publish())
        self.assertEqual(self.api.writes(), [])

    def test_changed_published_asset_or_wrong_tag_is_never_overwritten(self):
        self.publish()
        for target in ["asset", "tag"]:
            with self.subTest(target=target):
                original = copy.deepcopy(self.api.assets)
                self.api.log.clear()
                if target == "asset":
                    self.api.assets[p.MANIFEST]["digest"] = "sha256:" + "0" * 64
                else:
                    self.api.assets = original
                    self.api.tag = "3" * 40
                with self.assertRaises(p.PublishError):
                    self.publish()
                self.assertEqual(self.api.writes(), [])
                self.api.assets = original

    def test_new_older_version_cannot_supersede_newer_stable_release(self):
        self.api.history = [{"id": 99, "tag_name": "v2027.01.01-r1", "draft": False, "prerelease": False}]
        with self.assertRaisesRegex(p.PublishError, "newer stable release"):
            self.publish()
        self.assertEqual(self.api.writes(), [])

    def test_download_corruption_never_publishes(self):
        self.api.download_corrupt = True
        with self.assertRaises(p.PublishError):
            self.publish()
        self.assertTrue(self.api.release["draft"])
        self.assertFalse(any(item[0] == "PATCH" for item in self.api.log))

    def test_api_error_leaves_verified_draft_for_retry(self):
        self.api.fail_publish = True
        with self.assertRaises(p.PublishError):
            self.publish()
        self.assertTrue(self.api.release["draft"])
        self.api.fail_publish = False
        self.api.log.clear()
        self.publish()
        self.assertFalse(any(item[0] == "UPLOAD" for item in self.api.log))

    def test_advanced_head_and_unexpected_draft_asset_fail_closed(self):
        self.api.head = "2" * 40
        with self.assertRaises(p.PublishError):
            self.publish()
        self.assertEqual(self.api.writes(), [])
        self.api.head = COMMIT
        self.api.fail_publish = True
        with self.assertRaises(p.PublishError):
            self.publish()
        self.api.assets["house.json"] = {"name":"house.json"}
        self.api.log.clear()
        with self.assertRaises(p.PublishError):
            self.publish()
        self.assertEqual(self.api.writes(), [])


class Boundaries(unittest.TestCase):
    def test_cdns_never_receive_runner_token_and_errors_do_not_echo_it(self):
        api = p.GitHub("secret-test-token")
        requests = []
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self, limit): return b"firmware"
        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                if len(requests) == 1:
                    raise urllib.error.HTTPError(request.full_url, 302, "redirect", {"Location":"https://release-assets.githubusercontent.com/verified-file"}, io.BytesIO())
                return Response()
        api.opener = Opener()
        self.assertEqual(api.download(100, 8), b"firmware")
        self.assertEqual(requests[0].get_header("Authorization"), "Bearer secret-test-token")
        self.assertIsNone(requests[1].get_header("Authorization"))
        with self.assertRaises(p.PublishError):
            api.request("GET", "https://evil.example/file", binary=True)
        self.assertEqual(len(requests), 2)

    def test_workflow_is_pinned_main_only_scoped_and_commit_bound(self):
        text = (Path(__file__).parents[1] / "workflows/publish.yml").read_text()
        for expected in ["branches: [main]", "'release/**'", "contents: write", "persist-credentials: false", "ref: ${{ github.sha }}", "cancel-in-progress: false", "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"]:
            self.assertIn(expected, text)
        self.assertNotIn("pull_request", text)
        self.assertEqual(text.count("GITHUB_TOKEN:"), 1)
        self.assertIn("GITHUB_TOKEN: ${{ github.token }}", text)

    def test_checkout_files_are_bound_to_actual_immutable_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
            def git(*args): return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout
            git("config", "core.autocrlf", "false")
            git("config", "user.name", "Offline publication test")
            git("config", "user.email", "offline@example.invalid")
            fixture(root / "release")
            git("add", "release")
            git("commit", "-qm", "Synthetic release fixture")
            commit = git("rev-parse", "HEAD").decode().strip()
            manifest, files = p.validate(root / "release")
            previous = p.ROOT
            try:
                p.ROOT = root
                p.bind_commit(commit, files)
                files[p.MANIFEST] += b" "
                with self.assertRaises(p.PublishError):
                    p.bind_commit(commit, files)
                with self.assertRaises(p.PublishError):
                    p.bind_commit("f" * 40, files)
            finally:
                p.ROOT = previous


if __name__ == "__main__":
    unittest.main(verbosity=2)
