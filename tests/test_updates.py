"""Offline GitHub release selection, redirect and portable download tests."""

import hashlib
import io
import json
import tempfile
import unittest
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch

from updater import updates as u

APP = "PaperBridge"
LINK = "PaperBridge-Link"
ZIP = b"synthetic ZIP data" * 12000


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checksum(name):
    return f"{digest(ZIP)}  {name}\n".encode()


def release(tag="v1.2.0-rc.10", product=APP, **fields):
    name = f"{product}-{tag.removeprefix('v')}-Windows-x64.zip"
    assets = [
        {
            "name": filename,
            "size": len(data),
            "digest": "sha256:" + digest(data),
            "browser_download_url": f"{u.RELEASES_URL}/download/{tag}/{filename}",
            "state": "uploaded",
        }
        for filename, data in ((name, ZIP), (name + ".sha256", checksum(name)))
    ]
    return dict(tag_name=tag, assets=assets, body="更新说明", **fields)


class Response(io.BytesIO):
    def __init__(self, data=b"", status=200, location="", length=None):
        super().__init__(data)
        self.status = status
        self.headers = {"Location": location, "Content-Length": length}

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


class SelectionTest(unittest.TestCase):
    def test_semver(self):
        tags = "v1.2.3-alpha 1.2.3-alpha.1 1.2.3-beta 1.2.3-rc.2 1.2.3-rc.10 1.2.3 1.10.0"
        keys = [u.version_key(tag) for tag in tags.split()]
        self.assertTrue(all(left < right for left, right in pairwise(keys)))
        self.assertEqual(u.version_key("1.2.0+001"), u.version_key("v1.2.0"))
        for invalid in ("1.0", "1.2.03", "1.2.3-rc.01", "1.0.0-a..b", "1.2.3/other", "１.2.3", None):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                u.version_key(invalid)

    def test_channels_flags_and_order(self):
        releases = [
            release("v9.0.0", draft=True),
            release("2.0.0-alpha.1"),
            release("v1.2.0-rc.10", prerelease=True),
            release("1.3.0", prerelease=True),
            release("1.2.0-rc.2"),
            release("1.2.0-beta.2"),
            release("1.1.0"),
            {"tag_name": False},
        ]
        for channel, latest in (
            ("stable", "1.1.0"),
            ("beta", "v1.2.0-rc.10"),
            ("alpha", "2.0.0-alpha.1"),
        ):
            result = u.select_release(releases, APP, channel, "1.0.0")
            self.assertEqual(result.tag, latest)
            self.assertEqual(result.version, latest.removeprefix("v"))
            self.assertEqual(result.url, f"{u.RELEASES_URL}/tag/{latest}")
            self.assertEqual(result.notes, "更新说明")
            self.assertIsNone(u.select_release(releases, APP, channel, latest))
        self.assertIsNone(u.select_release(releases, APP, "alpha", "7.0.0"))
        self.assertIsNone(u.select_release([], APP, "beta", "0.1.0"))

    def test_match_exact_product_and_version(self):
        both = release()
        both["assets"].extend(release(product=LINK)["assets"])
        for product in (APP, LINK):
            found = u.select_release([both], product, "beta", "1.1.0")
            self.assertEqual(found.filename, f"{product}-1.2.0-rc.10-Windows-x64.zip")
        newest = release("2.0.0", LINK)
        with self.assertRaises(u.UpdateError):
            u.select_release([both, newest], APP, "beta", "1.0.0")
        with self.assertRaises(u.UpdateError):
            u.select_release([release()], LINK, "beta", "1.0.0")

    def test_public_beta_excludes_unclassified_prereleases(self):
        for row in (release("2.0.0-dev.1"), release("2.0.0", prerelease=True), release("2.0.0-alpha.1")):
            self.assertIsNone(u.select_release([row], APP, "beta", "1.0.0"))
            self.assertIsNone(u.select_release([row], APP, "stable", "1.0.0"))
            self.assertIsNotNone(u.select_release([row], APP, "alpha", "1.0.0"))
        self.assertIsNotNone(u.select_release([release("2.0.0-beta.1")], APP, "beta", "1.0.0"))

    def test_incomplete_or_untrusted_metadata(self):
        for update in (
            {"name": "PaperBridge-1.0.0-Windows-x64.zip"},
            {"browser_download_url": "https://github.com/others/other/releases/download/v1/update.zip"},
            {"size": True},
            {"size": -1},
            {"size": 300 * 1024**2},
            {"state": "new"},
            {"digest": "sha256:12345"},
        ):
            row = release()
            row["assets"][0].update(update)
            with self.subTest(update=update), self.assertRaises(u.UpdateError):
                u.select_release([row], APP, "beta", "1.1.0")
        for assets in ([], None, release()["assets"][:1], release()["assets"] * 2):
            with self.assertRaises(u.UpdateError):
                u.select_release([{**release(), "assets": assets}], APP, "beta", "1.1.0")


class DownloadTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.conn = self.enterContext(patch("updater.updates.http.client.HTTPSConnection"))
        self.reply = self.conn.return_value.getresponse
        self.latest = u.select_release([release()], APP, "beta", "1.1.0")
        self.sidecar = checksum(self.latest.filename)

    def test_api(self):
        self.reply.side_effect = [Response(json.dumps([release()]).encode("utf-8"))]
        self.assertEqual(u.check_updates(APP, "beta", "1.1.0"), self.latest)
        self.assertEqual(self.conn.call_args.args[0], "api.github.com")
        request = self.conn.return_value.request.call_args
        self.assertEqual(request.args[1], "/repos/LoidInfinity/Paper-Bridge/releases?per_page=100")
        self.assertNotIn("Authorization", request.kwargs["headers"])
        self.assertNotIn("Cookie", request.kwargs["headers"])

    def test_api_errors_do_not_echo_responses(self):
        for response in (
            Response(b"SECRET", status=429),
            Response(b"SECRET", status=500),
            Response(b"SECRET"),
            Response(b'{"SECRET":true}'),
            Response(length=str(9 * 1024**2)),
            Response(b"[]", length="99"),
            OSError("SECRET"),
        ):
            self.reply.side_effect = [response]
            with self.assertRaises(u.UpdateError) as result:
                u.check_updates(APP, "stable", "1.0.0")
            self.assertNotIn("SECRET", str(result.exception))

    def test_verified_download_and_progress(self):
        self.reply.side_effect = [
            Response(self.sidecar),
            Response(status=302, location="https://release-assets.githubusercontent.com/download?id=1"),
            Response(ZIP, length=str(len(ZIP))),
        ]
        calls = []
        path, sha = u.fetch_update(self.latest, self.folder, lambda d, t: calls.append((d, t)))
        self.assertEqual(path, self.folder / self.latest.filename)
        self.assertEqual(path.read_bytes(), ZIP)
        self.assertEqual(sha, digest(ZIP))
        self.assertEqual(calls[-1], (len(ZIP), len(ZIP)))
        self.assertEqual(self.conn.call_args.args[0], "release-assets.githubusercontent.com")
        self.assertEqual(self.conn.return_value.request.call_args.args[1], "/download?id=1")

    def test_redirects_fail_closed_before_second_request(self):
        for location in (
            "http://objects.githubusercontent.com/x",
            "https://release-assets.githubusercontent.com.other.test/x",
            "https://objects.githubusercontent.com@other.test/x",
            "https://127.0.0.1/x",
            "https://github.com/other/project",
        ):
            self.conn.reset_mock()
            self.reply.side_effect = [Response(status=302, location=location + "?SECRET")]
            with self.assertRaises(u.UpdateError) as result:
                u.fetch_update(self.latest, self.folder)
            self.assertNotIn("SECRET", str(result.exception))
            self.assertEqual(self.conn.call_count, 1)

    def test_length_and_digest_failures_leave_no_files(self):
        for payload in (ZIP[:-1], ZIP + b"x", b"0" * len(ZIP)):
            self.reply.side_effect = [Response(self.sidecar), Response(payload)]
            with self.assertRaises(u.UpdateError):
                u.fetch_update(self.latest, self.folder)
            self.assertFalse(list(self.folder.iterdir()))
        for asset in (0, 1):
            row = release()
            row["assets"][asset]["digest"] = "sha256:" + "0" * 64
            self.reply.side_effect = [Response(self.sidecar)]
            with self.assertRaises(u.UpdateError):
                u.fetch_update(u.select_release([row], APP, "beta", "1.1.0"), self.folder)
            self.assertFalse(list(self.folder.iterdir()))

    def test_required_checksum_filename_even_without_api_digest(self):
        row = release()
        for asset in row["assets"]:
            asset.pop("digest")
        latest = u.select_release([row], APP, "beta", "1.1.0")
        self.reply.side_effect = [Response(self.sidecar.replace(b"Paper", b"Wrong"))]
        with self.assertRaises(u.UpdateError):
            u.fetch_update(latest, self.folder)
        self.reply.side_effect = [Response(self.sidecar), Response(ZIP)]
        self.assertEqual(u.fetch_update(latest, self.folder)[1], digest(ZIP))

    def test_cancel_before_and_during_download(self):
        with self.assertRaises(u.UpdateCancelled):
            u.fetch_update(self.latest, self.folder, cancelled=lambda: True)
        self.conn.assert_not_called()
        self.reply.side_effect = [Response(self.sidecar), Response(ZIP)]
        downloaded = []
        with self.assertRaises(u.UpdateCancelled):
            u.fetch_update(
                self.latest, self.folder, lambda d, t: downloaded.append(d), lambda: bool(downloaded)
            )
        self.assertFalse(list(self.folder.iterdir()))

    def test_do_not_replace_preexisting_file(self):
        target = self.folder / self.latest.filename
        target.write_bytes(b"existing")
        self.reply.side_effect = [Response(self.sidecar), Response(ZIP)]
        with self.assertRaises(u.UpdateError):
            u.fetch_update(self.latest, self.folder)
        self.assertEqual(target.read_bytes(), b"existing")
        self.assertEqual(list(self.folder.iterdir()), [target])
