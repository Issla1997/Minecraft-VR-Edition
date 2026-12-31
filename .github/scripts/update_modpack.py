#!/usr/bin/env python3
"""Update Modrinth-hosted contents of a Fabric .mrpack without touching overrides."""
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

API = "https://api.modrinth.com/v2"
META = "https://meta.fabricmc.net/v2"
PACK = Path(os.environ.get("MRPACK_PATH", "Minecraft VR Edition.mrpack"))
USER_AGENT = "Minecraft-VR-Edition-Updater/1.0 (GitHub Actions)"
TIMEOUT = 30


def get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if exc.code != 429 and exc.code < 500:
                raise
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)
        except (urllib.error.URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2 ** attempt)


def api(path, params=None):
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return get_json(url)


def version_for_hash(sha1):
    return api("/version_file/" + urllib.parse.quote(sha1, safe=""), {"algorithm": "sha1"})


def latest_project_version(project_id, mc_version, project_type):
    params = {"game_versions": json.dumps([mc_version])}
    if project_type == "mod":
        params["loaders"] = json.dumps(["fabric"])
    versions = api("/project/" + project_id + "/version", params)
    if not versions:
        return None
    # The API returns versions newest-first. Require an explicit MC match.
    matches = [v for v in versions if mc_version in v.get("game_versions", [])]
    return matches[0] if matches else None


def primary_file(version):
    files = version.get("files", [])
    if not files:
        return None
    return next((f for f in files if f.get("primary")), files[0])


def main():
    if not PACK.is_file():
        raise SystemExit(f"ERROR: Modpack not found: {PACK}")
    with zipfile.ZipFile(PACK, "r") as source:
        try:
            index = json.loads(source.read("modrinth.index.json"))
        except KeyError:
            raise SystemExit("ERROR: This .mrpack has no modrinth.index.json")

        dependencies = index.setdefault("dependencies", {})
        if not dependencies.get("fabric-loader"):
            raise SystemExit("ERROR: The pack does not declare a Fabric Loader dependency.")
        old_mc = dependencies.get("minecraft")
        if not old_mc:
            raise SystemExit("ERROR: Minecraft dependency is missing.")

        files = index.get("files", [])
        projects = {}
        unverified_mods = []
        skipped_assets = []

        # Resolve indexed files to their Modrinth projects using their SHA-1.
        for item in files:
            path = item.get("path", "")
            hashes = item.get("hashes", {})
            sha1 = hashes.get("sha1")
            if not sha1:
                if path.lower().startswith("mods/"):
                    unverified_mods.append(path)
                continue
            try:
                old_version = version_for_hash(sha1)
            except Exception as exc:
                print(f"WARNING: Could not resolve {path}: {exc}")
                old_version = None
            if not old_version or not old_version.get("project_id"):
                if path.lower().startswith("mods/"):
                    unverified_mods.append(path)
                elif path.lower().startswith(("resourcepacks/", "shaderpacks/")):
                    skipped_assets.append(path)
                continue
            project_id = old_version["project_id"]
            if project_id not in projects:
                project = api("/project/" + project_id)
                if not project:
                    if path.lower().startswith("mods/"):
                        unverified_mods.append(path)
                    else:
                        skipped_assets.append(path)
                    continue
                projects[project_id] = {
                    "project": project,
                    "old_version": old_version,
                    "paths": [],
                }
            projects[project_id]["paths"].append(item)

        if unverified_mods:
            print("ERROR: These mod files could not be verified on Modrinth:")
            for path in unverified_mods:
                print(" - " + path)
            raise SystemExit("Refusing to upgrade Minecraft while mod compatibility is unknown.")

        # Candidate Minecraft versions, newest stable first.
        game_versions = api("/tag/game_version")
        candidates = [
            v["version"] for v in game_versions
            if v.get("version_type") == "release" and v.get("version")
        ]
        candidates = list(dict.fromkeys(candidates))
        # Prefer versions no older than the pack's current MC version where possible.
        if old_mc in candidates:
            candidates = candidates[:candidates.index(old_mc) + 1]

        chosen_mc = None
        chosen_versions = {}
        for candidate in candidates:
            resolved = {}
            compatible = True
            for project_id, info in projects.items():
                ptype = info["project"].get("project_type")
                if ptype not in ("mod", "resourcepack", "shader"):
                    continue
                new_version = latest_project_version(project_id, candidate, ptype)
                if not new_version or not primary_file(new_version):
                    compatible = False
                    break
                resolved[project_id] = new_version
            if compatible:
                chosen_mc = candidate
                chosen_versions = resolved
                break

        if not chosen_mc:
            raise SystemExit("ERROR: No Minecraft release was found that all verified Modrinth projects support.")

        # Pick the newest Fabric Loader release for the selected Minecraft version.
        loader_versions = get_json(f"{META}/versions/loader/{urllib.parse.quote(chosen_mc, safe='')}")
        if not loader_versions:
            raise SystemExit(f"ERROR: Fabric has no loader build for Minecraft {chosen_mc}.")
        loader_version = loader_versions[0]["loader"]["version"]

        changed = []
        for project_id, new_version in chosen_versions.items():
            new_file = primary_file(new_version)
            info = projects[project_id]
            for item in info["paths"]:
                old_name = item.get("path", "").rsplit("/", 1)[-1]
                new_name = new_file.get("filename") or old_name
                parent = item.get("path", "").rsplit("/", 1)[0] if "/" in item.get("path", "") else ""
                item["path"] = (parent + "/" if parent else "") + new_name
                item["hashes"] = new_file.get("hashes", {})
                item["downloads"] = [new_file["url"]] if new_file.get("url") else item.get("downloads", [])
                changed.append((old_name, new_name, info["project"].get("title", project_id)))

        dependencies["minecraft"] = chosen_mc
        dependencies["fabric-loader"] = loader_version

        # Rebuild the archive with only its index changed; all overrides and other
        # archive entries are copied byte-for-byte.
        index_bytes = (json.dumps(index, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        fd, temp_name = tempfile.mkstemp(suffix=".mrpack", dir=str(PACK.parent))
        os.close(fd)
        try:
            with zipfile.ZipFile(temp_name, "w") as target:
                for entry in source.infolist():
                    data = index_bytes if entry.filename == "modrinth.index.json" else source.read(entry.filename)
                    target.writestr(entry, data)
            shutil.move(temp_name, PACK)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    print(f"Updated Minecraft: {old_mc} -> {chosen_mc}")
    print(f"Updated Fabric Loader: {loader_version}")
    print(f"Updated {len(changed)} indexed Modrinth file(s).")
    for old_name, new_name, title in changed:
        print(f" - {title}: {old_name} -> {new_name}")
    if skipped_assets:
        print("NOTICE: These non-Modrinth or unverified resource/shader files were preserved:")
        for path in skipped_assets:
            print(" - " + path)
    if not changed and chosen_mc == old_mc:
        print("No compatible Modrinth updates were available.")


if __name__ == "__main__":
    main()
