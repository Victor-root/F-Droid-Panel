from __future__ import annotations

import json
import struct
import subprocess
import sys
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fdroid_panel import yamlfile
from fdroid_panel.apps import InvalidInput, image_dimensions

from .conftest import Api, needs_fdroid, wait_for_job

MAKE_APK = Path(__file__).resolve().parents[2] / "tools" / "fixtures" / "make_apk.py"


def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = (b"\x00" + b"\x10\x20\x30" * width) * height
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def test_image_dimensions() -> None:
    assert image_dimensions(png(3, 2)) == (".png", 3, 2)
    with pytest.raises(InvalidInput):
        image_dimensions(b"GIF89a....")


def build_apk(
    keys: Path,
    out: Path,
    package: str,
    code: int,
    key: str = "dev",
    label: str = "App",
    adaptive: bool = False,
    webp: bool = False,
) -> Path:
    subprocess.run(
        [
            sys.executable,
            str(MAKE_APK),
            "--package",
            package,
            "--version-code",
            str(code),
            "--version-name",
            f"1.{code}",
            "--label",
            label,
            "--keystore",
            str(keys / f"{key}.p12"),
            "--dname",
            f"CN=Fixture signer {key}",
            "--out",
            str(out),
            "--permission",
            "android.permission.CAMERA",
            *(["--adaptive-icon"] if adaptive else []),
            *(["--webp-icon"] if webp else []),
        ],
        check=True,
        capture_output=True,
    )
    return out


def upload(api: Api, repository_id: int, apk: Path, chunk: int = 4096) -> dict[str, Any]:
    data = apk.read_bytes()
    created = api.post(f"/repositories/{repository_id}/uploads", {"filename": apk.name, "size": len(data)})
    assert created.status_code == 201, created.text
    upload_id = created.json()["id"]
    result: dict[str, Any] = {}
    for offset in range(0, len(data), chunk):
        response = api.client.put(
            f"/admin/api/repositories/{repository_id}/uploads/{upload_id}",
            params={"offset": offset},
            content=data[offset : offset + chunk],
            headers={
                "X-Requested-With": "fdroid-panel",
                "X-CSRF-Token": api.csrf,
                "Content-Type": "application/octet-stream",
            },
        )
        assert response.status_code == 200, response.text
        result = response.json()
    return result


@pytest.fixture
def imported(fdroid_admin: Api, repository_copy: Callable[[str], Path]) -> tuple[Api, int, Path]:
    path = repository_copy("small")
    response = fdroid_admin.post("/repositories/import", {"path": str(path), "slug": "small"})
    assert response.status_code == 201, response.text
    return fdroid_admin, response.json()["id"], path


@needs_fdroid
def test_list_apps(imported: tuple[Api, int, Path]) -> None:
    api, repository_id, _ = imported
    apps = api.get(f"/repositories/{repository_id}/apps").json()
    assert [(app["packageName"], app["versions"], app["latestVersionName"]) for app in apps] == [
        ("org.example.alpha", 2, "1.2"),
        ("org.example.beta", 1, "1.10"),
    ]
    assert api.client.get(apps[0]["iconUrl"]).headers["content-type"] == "image/png"


@needs_fdroid
def test_new_version_upload_and_publish(
    imported: tuple[Api, int, Path], fixture_repositories: Path, tmp_path: Path
) -> None:
    api, repository_id, path = imported
    keys = fixture_repositories / "_signing-keys"
    result = upload(api, repository_id, build_apk(keys, tmp_path / "a3.apk", "org.example.alpha", 3))
    assert result["status"] == "ready", result
    assert result["checks"]["newApp"] is False
    assert result["checks"]["warnings"] == [
        {"code": "new_permissions", "params": {"permissions": ["android.permission.CAMERA"]}}
    ]

    added = api.post(f"/repositories/{repository_id}/uploads/{result['id']}/add", {}).json()
    assert added == {"packageName": "org.example.alpha", "newApp": False, "publishJobId": None}
    assert (path / "repo" / "org.example.alpha_3.apk").is_file()
    detail = api.get(f"/repositories/{repository_id}/apps/org.example.alpha").json()
    assert [(v["versionCode"], v["published"]) for v in detail["versionList"]] == [
        (3, False),
        (2, True),
        (1, True),
    ]
    assert api.get(f"/repositories/{repository_id}").json()["changes"][0]["kind"] == "version_added"

    job = wait_for_job(api, api.post(f"/repositories/{repository_id}/publish").json()["jobId"])
    assert job["status"] == "succeeded" and job["result"]["versions"] == 4


@needs_fdroid
def test_uploads_are_checked(
    imported: tuple[Api, int, Path], fixture_repositories: Path, tmp_path: Path
) -> None:
    api, repository_id, _ = imported
    keys = fixture_repositories / "_signing-keys"
    other = upload(
        api, repository_id, build_apk(keys, tmp_path / "o.apk", "org.example.alpha", 5, key="other")
    )
    assert other["status"] == "rejected"
    assert other["checks"]["blocking"][0]["code"] == "signer_mismatch"
    same = upload(api, repository_id, build_apk(keys, tmp_path / "s.apk", "org.example.alpha", 2))
    assert same["checks"]["blocking"] == [{"code": "version_exists", "params": {"version": "1.2"}}]
    assert api.post(f"/repositories/{repository_id}/uploads/{same['id']}/add", {}).status_code == 409

    not_apk = tmp_path / "broken.apk"
    not_apk.write_bytes(b"not a zip")
    assert upload(api, repository_id, not_apk)["checks"]["blocking"] == [{"code": "not_an_apk", "params": {}}]
    bundle = api.post(f"/repositories/{repository_id}/uploads", {"filename": "app.aab", "size": 10})
    assert bundle.json()["error"]["code"] == "bundle_not_supported"


@needs_fdroid
def test_new_app(imported: tuple[Api, int, Path], fixture_repositories: Path, tmp_path: Path) -> None:
    api, repository_id, path = imported
    keys = fixture_repositories / "_signing-keys"
    result = upload(
        api,
        repository_id,
        build_apk(
            keys, tmp_path / "n.apk", "org.example.newapp", 1, label="Brand new", adaptive=True, webp=True
        ),
    )
    second = upload(api, repository_id, build_apk(keys, tmp_path / "n2.apk", "org.example.newapp", 2))
    third = upload(api, repository_id, build_apk(keys, tmp_path / "n3.apk", "org.example.newapp", 3))
    assert result["checks"]["newApp"] is True and result["info"]["versionCode"] == 1
    assert second["checks"]["newApp"] is True
    assert (
        api.client.get(f"/admin/api/repositories/{repository_id}/uploads/{result['id']}/icon").status_code
        == 200
    )
    api.post(
        f"/repositories/{repository_id}/uploads/{result['id']}/add",
        {"summary": "Does new things", "categories": ["Tools"]},
    )
    # Checked again: once the first version is in, the second one is a new version of that app.
    assert (
        api.get(f"/repositories/{repository_id}/uploads/{second['id']}").json()["checks"]["newApp"] is False
    )

    # The icon comes from the APK, even when its launcher icon is adaptive, which fdroidserver does not
    # extract: the panel draws its layers, not the WebP bitmaps kept for older Android, as a PNG.
    icon = api.client.get(f"/admin/api/repositories/{repository_id}/apps/org.example.newapp/icon")
    assert icon.status_code == 200 and image_dimensions(icon.content) == (".png", 512, 512)
    graphic = path / "metadata" / "org.example.newapp" / "en-US" / "images" / "icon.png"
    assert graphic.read_bytes() == icon.content
    metadata = yamlfile.load(path / "metadata" / "org.example.newapp.yml")
    assert metadata["Categories"] == ["Tools"] and len(metadata["AllowedAPKSigningKeys"]) == 64
    assert (path / "metadata" / "org.example.newapp" / "en-US" / "name.txt").read_text() == "Brand new\n"
    job = wait_for_job(api, api.post(f"/repositories/{repository_id}/publish").json()["jobId"])
    assert job["result"]["apps"] == 3 and job["result"]["leftOut"] == []
    index = json.loads((path / "repo" / "index-v2.json").read_text())
    assert "icon" in index["packages"]["org.example.newapp"]["metadata"]

    # An icon taken from an older APK follows the icon of the new version.
    api.post(f"/repositories/{repository_id}/uploads/{second['id']}/add", {})
    assert image_dimensions(graphic.read_bytes()) == (".png", 144, 144)

    # An icon someone chose is kept.
    graphic.write_bytes(png(64, 64))
    api.post(f"/repositories/{repository_id}/uploads/{third['id']}/add", {})
    assert graphic.read_bytes() == png(64, 64)

    # Until someone asks for the icon of the APK again.
    url = f"/repositories/{repository_id}/apps/org.example.newapp/graphics/en-US/icon/apk"
    assert api.post(url, {}).status_code == 200
    assert image_dimensions(graphic.read_bytes()) == (".png", 144, 144)


@needs_fdroid
def test_texts_graphics_and_screenshots(fdroid_admin: Api, repository_copy: Callable[[str], Path]) -> None:
    path = repository_copy("hand-written")
    repository_id = fdroid_admin.post("/repositories/import", {"path": str(path), "slug": "hw"}).json()["id"]
    base = f"/repositories/{repository_id}/apps/org.example.handwritten"
    detail = fdroid_admin.get(base).json()
    assert detail["legacyTexts"]["name"] == "Hand written"

    detail = fdroid_admin.put(
        f"{base}/texts/fr-FR", {"name": "Écrit à la main", "summary": "Résumé", "description": "Texte."}
    ).json()
    assert detail["legacyTexts"] == {}
    assert {locale["locale"]: locale["name"] for locale in detail["locales"]} == {
        "en-US": "Hand written",
        "fr-FR": "Écrit à la main",
    }
    text = (path / "metadata" / "org.example.handwritten.yml").read_text()
    assert "\nName:" not in text and text.startswith("# Maintained by hand")

    headers = {"X-Requested-With": "fdroid-panel", "X-CSRF-Token": fdroid_admin.csrf}
    url = f"/admin/api{base}"
    assert (
        fdroid_admin.client.put(
            f"{url}/graphics/en-US/icon", content=png(512, 512), headers=headers
        ).status_code
        == 200
    )
    assert (
        fdroid_admin.client.put(f"{url}/graphics/en-US/icon", content=b"nope", headers=headers).json()[
            "error"
        ]["code"]
        == "unsupported_image"
    )
    for size in (10, 20, 30):
        fdroid_admin.client.post(
            f"{url}/screenshots/en-US/phoneScreenshots", content=png(size, size), headers=headers
        )
    shots = fdroid_admin.get(base).json()["locales"][0]["screenshots"]["phoneScreenshots"]
    assert [shot.rsplit("/", 1)[1] for shot in shots] == ["01.png", "02.png", "03.png"]
    reordered = fdroid_admin.put(
        f"{base}/screenshots/en-US/phoneScreenshots", {"order": ["03.png", "01.png", "02.png"]}
    ).json()
    first = fdroid_admin.client.get(reordered["locales"][0]["screenshots"]["phoneScreenshots"][0])
    assert image_dimensions(first.content)[1] == 30
    fdroid_admin.delete(f"{base}/screenshots/en-US/phoneScreenshots/02.png")
    assert len(fdroid_admin.get(base).json()["locales"][0]["screenshots"]["phoneScreenshots"]) == 2

    job = wait_for_job(
        fdroid_admin, fdroid_admin.post(f"/repositories/{repository_id}/publish").json()["jobId"]
    )
    assert job["status"] == "succeeded"
    metadata = json.loads((path / "repo" / "index-v2.json").read_text())["packages"][
        "org.example.handwritten"
    ]["metadata"]
    assert metadata["name"] == {"en-US": "Hand written", "fr-FR": "Écrit à la main"}
    assert len(metadata["screenshots"]["phone"]["en-US"]) == 2


@needs_fdroid
def test_delete_version_and_app(imported: tuple[Api, int, Path]) -> None:
    api, repository_id, path = imported
    assert api.delete(f"/repositories/{repository_id}/apps/org.example.alpha/versions/1").status_code == 204
    assert not (path / "repo" / "org.example.alpha_1.apk").exists()
    assert api.delete(f"/repositories/{repository_id}/apps/org.example.beta").status_code == 204
    assert not (path / "metadata" / "org.example.beta.yml").exists()
    backups = api.get(f"/repositories/{repository_id}/backups").json()
    assert {"delete-version", "delete-app"} <= {backup["reason"] for backup in backups}

    # The publication makes the deletions final: their backups, which hold the APKs, go.
    job = wait_for_job(api, api.post(f"/repositories/{repository_id}/publish").json()["jobId"])
    assert job["result"]["apps"] == 1 and job["result"]["versions"] == 1
    backups = api.get(f"/repositories/{repository_id}/backups").json()
    assert not {"delete-version", "delete-app"} & {backup["reason"] for backup in backups}


@needs_fdroid
def test_categories(imported: tuple[Api, int, Path]) -> None:
    api, repository_id, path = imported
    categories = api.put(
        f"/repositories/{repository_id}/categories",
        {
            "categories": [
                {"id": "Tools", "names": {"en-US": "Tools", "fr": "Outils"}},
                {"id": "Games", "names": {"en-US": "Games"}},
            ]
        },
    ).json()
    assert {category["id"]: category["apps"] for category in categories} == {"Games": 0, "Tools": 2}
    assert yamlfile.load(path / "config" / "fr" / "categories.yml")["Tools"]["name"] == "Outils"

    # Choosing a category of F-Droid defines it with its translated names, next to the others.
    official = api.get(f"/repositories/{repository_id}/categories/official").json()
    assert {"id": "Navigation", "names": {"en-US": "Navigation", "fr": "Navigation"}} in official
    api.put(
        f"/repositories/{repository_id}/apps/org.example.alpha/metadata",
        {"values": {"Categories": ["Tools", "Weather"]}},
    )
    assert yamlfile.load(path / "config" / "categories.yml")["Weather"]["name"] == "Weather"
    translated = yamlfile.load(path / "config" / "fr" / "categories.yml")
    assert translated["Weather"]["name"] == "Météo" and translated["Tools"]["name"] == "Outils"
    job = wait_for_job(api, api.post(f"/repositories/{repository_id}/publish").json()["jobId"])
    assert job["status"] == "succeeded"
    index = json.loads((path / "repo" / "index-v2.json").read_text())
    assert index["repo"]["categories"]["Weather"]["name"] == {"en-US": "Weather", "fr": "Météo"}

    # A removed category does not come back from its translation.
    base = f"/repositories/{repository_id}"
    api.put(f"{base}/apps/org.example.alpha/metadata", {"values": {"Categories": ["Tools"]}})
    tools = {"id": "Tools", "names": {"en-US": "Tools"}}
    categories = api.put(f"{base}/categories", {"categories": [tools]}).json()
    assert [category["id"] for category in categories] == ["Tools"]
    assert not (path / "config" / "fr" / "categories.yml").exists()


@needs_fdroid
def test_download_counts(imported: tuple[Api, int, Path]) -> None:
    api, repository_id, path = imported
    repo = f"/{api.get(f'/repositories/{repository_id}').json()['urlPrefix']}/repo"
    files = sorted(file.name for file in (path / "repo").glob("org.example.alpha_*.apk"))
    assert api.client.get(f"{repo}/{files[0]}").status_code == 200
    # The rest of a download already counted, a check without download and a download from the start.
    api.client.get(f"{repo}/{files[0]}", headers={"Range": "bytes=100-"})
    api.client.head(f"{repo}/{files[0]}")
    api.client.get(f"{repo}/{files[1]}", headers={"Range": "bytes=0-"})
    api.client.get(f"{repo}/missing.apk")

    apps = api.get(f"/repositories/{repository_id}/apps").json()
    assert next(app for app in apps if app["packageName"] == "org.example.alpha")["downloads"] == 2
    detail = api.get(f"/repositories/{repository_id}/apps/org.example.alpha").json()
    assert detail["downloadsLast30Days"] == 2
    assert {version["file"]: version["downloads"] for version in detail["versionList"]} == {
        files[0]: 1,
        files[1]: 1,
    }


@contextmanager
def signed_out(client: TestClient) -> Iterator[TestClient]:
    """The same server without the session cookie, as a build script calls it."""
    saved = client.cookies
    client.cookies = type(saved)()
    try:
        yield client
    finally:
        client.cookies = saved


def key_upload(client: TestClient, key: str, repository_id: int, apk: Path) -> dict[str, Any]:
    """What a build script does: no cookie, no CSRF token, the key in an Authorization header."""
    headers = {"Authorization": f"Bearer {key}"}
    base = f"/admin/api/repositories/{repository_id}/uploads"
    data = apk.read_bytes()
    created = client.post(base, json={"filename": apk.name, "size": len(data)}, headers=headers)
    assert created.status_code == 201, created.text
    upload_id = created.json()["id"]
    for offset in range(0, len(data), 4096):
        part = client.put(
            f"{base}/{upload_id}",
            params={"offset": offset},
            content=data[offset : offset + 4096],
            headers={**headers, "Content-Type": "application/octet-stream"},
        )
        assert part.status_code == 200, part.text
    assert part.json()["status"] == "ready", part.json()
    added: dict[str, Any] = client.post(f"{base}/{upload_id}/add", json={}, headers=headers).json()
    return added


@needs_fdroid
def test_upload_keys(imported: tuple[Api, int, Path], fixture_repositories: Path, tmp_path: Path) -> None:
    api, repository_id, path = imported
    keys = fixture_repositories / "_signing-keys"
    base = f"/repositories/{repository_id}/keys"
    uploads = f"/admin/api/repositories/{repository_id}/uploads"
    created = api.post(base, {"name": "Android Studio"}).json()
    publisher = api.post(base, {"name": "CI", "canPublish": True}).json()
    assert created["key"].startswith("fdp_") and created["hint"] == created["key"][-4:]
    assert [key["name"] for key in api.get(base).json()] == ["Android Studio", "CI"]
    assert "key" not in api.get(base).json()[0]
    apks = [build_apk(keys, tmp_path / f"a{code}.apk", "org.example.alpha", code) for code in (3, 4)]
    bearer = {"Authorization": f"Bearer {created['key']}"}

    with signed_out(api.client) as script:
        # Added, but published only by the repository option, which is off.
        added = key_upload(script, created["key"], repository_id, apks[0])
        assert added == {"packageName": "org.example.alpha", "newApp": False, "publishJobId": None}
        # A key allowed to publish does, whatever the option.
        published = key_upload(script, publisher["key"], repository_id, apks[1])
        # A key opens nothing else, and no other repository.
        assert script.get(f"/admin/api/repositories/{repository_id}/apps", headers=bearer).status_code == 401
        other = {"filename": "a.apk", "size": 1}
        assert (
            script.post("/admin/api/repositories/999/uploads", json=other, headers=bearer).status_code == 404
        )
        wrong = script.post(uploads, json=other, headers={"Authorization": "Bearer fdp_nope"})
        assert wrong.json()["error"]["code"] == "invalid_key"

    assert (path / "repo" / "org.example.alpha_3.apk").is_file()
    assert wait_for_job(api, published["publishJobId"])["status"] == "succeeded"
    assert any(event["details"].get("key") == "Android Studio" for event in api.get("/audit").json()["items"])

    assert api.delete(f"{base}/{created['id']}").status_code == 204
    with signed_out(api.client) as script:
        assert script.post(uploads, json=other, headers=bearer).status_code == 401


@needs_fdroid
def test_discard_changes(imported: tuple[Api, int, Path], fixture_repositories: Path, tmp_path: Path) -> None:
    api, repository_id, path = imported
    keys = fixture_repositories / "_signing-keys"
    base = f"/repositories/{repository_id}"
    headers = {"X-Requested-With": "fdroid-panel", "X-CSRF-Token": api.csrf}
    published = {
        file: file.read_bytes() for file in path.rglob("*") if file.is_file() and "repo" not in file.parts
    }
    published_apks = sorted(file.name for file in (path / "repo").glob("*.apk"))
    name = api.get(base).json()["name"]

    # One change of every kind.
    for apk in (
        build_apk(keys, tmp_path / "a3.apk", "org.example.alpha", 3),
        build_apk(keys, tmp_path / "n.apk", "org.example.newapp", 1, label="New", webp=True),
    ):
        api.post(f"{base}/uploads/{upload(api, repository_id, apk)['id']}/add", {"categories": ["Weather"]})
    assert api.delete(f"{base}/apps/org.example.alpha/versions/1").status_code == 204
    api.put(f"{base}/apps/org.example.beta/texts/fr-FR", {"name": "Bêta", "summary": "", "description": ""})
    api.put(f"{base}/settings", {"name": "Renamed", "description": "", "archiveOlder": 3})
    api.client.put(f"/admin/api{base}/icon", content=png(48, 48), headers=headers)
    assert len(api.get(base).json()["changes"]) == 6

    discarded = api.post(f"{base}/discard").json()
    assert discarded["changes"] == [] and discarded["name"] == name
    assert sorted(file.name for file in (path / "repo").glob("*.apk")) == published_apks
    now = {file: file.read_bytes() for file in path.rglob("*") if file.is_file() and "repo" not in file.parts}
    assert now == published
    assert not (path / "metadata" / "org.example.newapp").exists()
    # What was discarded stays in a backup.
    assert api.get(f"{base}/backups").json()[0]["reason"] == "discard"
    job = wait_for_job(api, api.post(f"{base}/publish").json()["jobId"])
    assert job["status"] == "succeeded" and job["result"]["versions"] == 3
