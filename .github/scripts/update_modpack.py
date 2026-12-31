#!/usr/bin/env python3
"""Update a Fabric Modrinth .mrpack to the newest mutually compatible Minecraft release."""
import json
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

API = "https://api.modrinth.com/v2"
FABRIC_META = "https://meta.fabricmc.net/v2"
PACK = Path(os.environ.get("MRPACK_PATH", "Minecraft VR Edition.mrpack"))
USER_AGENT = "Minecraft-VR-Edition-Updater/1.1"
TIMEOUT = 30
_cache = {}


def get_json(url):
    if url in _cache:
        return _cache[url]
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                result = json.loads(response.read().decode("utf-8"))
                _cache[url] = result
                return result
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                _cache[url] = None
                return None
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 4:
                raise
            retry_after = exc.headers.get("Retry-After")
            time.sleep(float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt)
        except (urllib.error.URLError, TimeoutError):
            if attempt == 4:
                raise
            time.sleep(2 ** attempt)
    return None


def api(path, params=None):
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return get_json(url)


def resolve_file(item):
    sha1 = item.get("hashes", {}).get("sha1")
    if not sha1:
        return None
    return api("/version_file/" + urllib.parse.quote(sha1, safe=""), {"algorithm": "sha1"})


def get_project_version(project_id, mc_version, project_type):
    params = {"game_versions": json.dumps([mc_version])}
    if project_type == "mod":
        params["loaders"] = json.dumps(["fabric"])
    versions = api("/project/" + urllib.parse.quote(project_id, safe="") + "/version", params)
    if not versions:
        return None
    # Modrinth returns project versions newest-first; still verify the exact filters.
    for version in versions:
        if mc_version not in version.get("game_versions", []):
            continue
        if project_type == "mod" and "fabric" not in version.get("loaders", []):
            continue
        return version
    return None


def choose_file(version, old_path):
    files = version.get("files", [])
    if not files:
        return None
    old_ext = Path(old_path).suffix.lower()
    same_extension = [item for item in files if Path(item.get("filename", "")).suffix.lower() == old_ext]
    candidates = same_extension or files
    return next((item for item in candidates if item.get("primary")), candidates[0])


def compatible_fabric_loader(mc_version):
    builds = get_json(FABRIC_META + "/versions/loader/" + urllib.parse.quote(mc_version, safe=""))
    if not builds:
        return None
    return builds[0].get("loader", {}).get("version")


def main():
    if not PACK.is_file():
        raise SystemExit("ERROR: Modpack not found: " + str(PACK))

    with zipfile.ZipFile(PACK, "r") as archive:
        try:
            index = json.loads(archive.read("modrinth.index.json").decode("utf-8"))
        except KeyError:
            raise SystemExit("ERROR: The archive has no modrinth.index.json.")

        dependencies = index.setdefault("dependencies", {})
        old_mc = dependencies.get("minecraft")
        if not old_mc or not dependencies.get("fabric-loader"):
            raise SystemExit("ERROR: Minecraft and Fabric Loader dependencies must both be declared.")

        indexed_files = index.get("files", [])
        projects = {}
        unknown_mods = []
        preserved_assets = []

        # Resolve every mod by its indexed SHA-1. Never guess compatibility for an
        # unidentified mod: doing so could produce a pack that cannot launch.
        for item in indexed_files:
            path = item.get("path", "")
            category = path.split("/", 1)[0].lower()
            try:
                version = resolve_file(item)
            except Exception as exc:
                print("WARNING: Could not resolve {}: {}".format(path, exc))
                version = None

            if not version or not version.get("project_id"):
                if category == "mods":
                    unknown_mods.append(path)
                elif category in ("resourcepacks", "shaderpacks"):
                    preserved_assets.append(path)
                continue

            project_id = version["project_id"]
            if project_id not in projects:
                project = api("/project/" + urllib.parse.quote(project_id, safe=""))
                if not project:
                    if category == "mods":
                        unknown_mods.append(path)
                    else:
                        preserved_assets.append(path)
                    continue
                projects[project_id] = {
                    "type": project.get("project_type"),
                    "title": project.get("title", project_id),
                    "files": [],
                }
            projects[project_id]["files"].append(item)

        if unknown_mods:
            print("ERROR: Cannot safely determine compatibility for these mod files:")
            for path in unknown_mods:
                print(" - " + path)
            raise SystemExit("No Minecraft upgrade was made because one or more mods could not be verified.")

        mod_projects = {
            project_id: info for project_id, info in projects.items()
            if info["type"] == "mod"
        }
        if not mod_projects:
            raise SystemExit("ERROR: No Modrinth-hosted Fabric mods were identified in the pack.")

        game_versions = api("/tag/game_version")
        candidates = [
            entry["version"] for entry in (game_versions or [])
            if entry.get("version_type") == "release" and entry.get("version")
        ]
        candidates = list(dict.fromkeys(candidates))

        # The Modrinth list is newest-first. Restrict to the current release and
        # newer releases so the updater never silently downgrades Minecraft.
        if old_mc in candidates:
            candidates = candidates[:candidates.index(old_mc) + 1]
        else:
            raise SystemExit("ERROR: Current Minecraft version {} is missing from Modrinth's release list.".format(old_mc))

        selected_mc = None
        selected_versions = {}
        selected_loader = None

        # A candidate is accepted only when EVERY mod has a Fabric release for it
        # and Fabric itself publishes a loader build for that Minecraft version.
        for candidate in candidates:
            candidate_versions = {}
            all_mods_compatible = True
            for project_id, info in mod_projects.items():
                version = get_project_version(project_id, candidate, "mod")
                if not version or not choose_file(version, info["files"][0].get("path", "")):
                    all_mods_compatible = False
                    break
                candidate_versions[project_id] = version

            if not all_mods_compatible:
                continue

            loader = compatible_fabric_loader(candidate)
            if not loader:
                continue

            # Update Modrinth-hosted resource packs and shaders when a matching
            # release exists. They do not block a Minecraft version supported by
            # every mod; unsupported/unlisted assets remain untouched.
            for project_id, info in projects.items():
                if info["type"] not in ("resourcepack", "shader"):
                    continue
                asset_version = get_project_version(project_id, candidate, info["type"])
                if asset_version and choose_file(asset_version, info["files"][0].get("path", "")):
                    candidate_versions[project_id] = asset_version

            selected_mc = candidate
            selected_versions = candidate_versions
            selected_loader = loader
            break

        if not selected_mc:
            raise SystemExit("ERROR: No newer-or-current Minecraft release is supported by every identified Fabric mod and Fabric Loader.")

        updated = []
        for project_id, version in selected_versions.items():
            info = projects[project_id]
            for item in info["files"]:
                old_path = item.get("path", "")
                new_file = choose_file(version, old_path)
                if not new_file or not new_file.get("url") or not new_file.get("hashes", {}).get("sha1"):
                    if info["type"] == "mod":
                        raise SystemExit("ERROR: Modrinth returned an incomplete file record for {}.".format(info["title"]))
                    continue

                parent = old_path.rsplit("/", 1)[0] if "/" in old_path else ""
                filename = new_file.get("filename") or Path(old_path).name
                item["path"] = (parent + "/" if parent else "") + filename
                item["hashes"] = new_file["hashes"]
                item["downloads"] = [new_file["url"]]
                if new_file.get("size") is not None:
                    item["fileSize"] = new_file["size"]
                updated.append((info["title"], old_path, item["path"]))

        dependencies["minecraft"] = selected_mc
        dependencies["fabric-loader"] = selected_loader

        # Rebuild transactionally: all overrides and non-index archive members
        # are copied unchanged; only the manifest is rewritten.
        manifest = (json.dumps(index, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        fd, temp_path = tempfile.mkstemp(suffix=".mrpack", dir=str(PACK.parent))
        os.close(fd)
        try:
            with zipfile.ZipFile(temp_path, "w") as output:
                for entry in archive.infolist():
                    payload = manifest if entry.filename == "modrinth.index.json" else archive.read(entry.filename)
                    output.writestr(entry, payload)
            # Validate the rebuilt archive before replacing the original.
            with zipfile.ZipFile(temp_path, "r") as check:
                if check.testzip() is not None:
                    raise SystemExit("ERROR: Rebuilt modpack failed ZIP integrity validation.")
                json.loads(check.read("modrinth.index.json").decode("utf-8"))
            shutil.move(temp_path, PACK)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    print("Minecraft: {} -> {}".format(old_mc, selected_mc))
    print("Fabric Loader: {}".format(selected_loader))
    print("Updated {} Modrinth file(s):".format(len(updated)))
    for title, old_path, new_path in updated:
        print(" - {}: {} -> {}".format(title, old_path, new_path))
    if preserved_assets:
        print("Preserved assets that could not be resolved on Modrinth:")
        for path in preserved_assets:
            print(" - " + path)
    if selected_mc == old_mc and not updated:
        print("The pack is already current for its mutually compatible Minecraft/Fabric versions.")


if __name__ == "__main__":
    main()
