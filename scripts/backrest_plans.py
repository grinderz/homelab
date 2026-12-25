"""Check the same snapshot boundaries in a managed seed and in Backrest's API."""

from pathlib import PurePosixPath

APPDATA = PurePosixPath("/userdata/appdata")
BASE_MOUNTS = {
    str(APPDATA): "APPDATA_DIR",
    "/data": "DATA_DIR",
    "/cache": "CACHE_DIR",
    "/repos/local": "REPO_DIR",
}
CHECKOUT_MOUNTS = {"/seed": "config", "/opt/quiesce": "bin"}


def overlaps(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def mount_aliases(reader, locations):
    """Map all ways Backrest can reach a host directory, including submounts."""
    aliases = {}
    for label, info in locations.items():
        if not info or info.get("Type", "bind") != "bind":
            continue
        source = PurePosixPath(info["Source"])
        for dest, mount in reader.items():
            if not mount or mount.get("Type", "bind") != "bind":
                continue
            parent = PurePosixPath(mount["Source"])
            if source.is_relative_to(parent):
                aliases[PurePosixPath(dest) / source.relative_to(parent)] = label
            elif parent.is_relative_to(source):
                aliases[PurePosixPath(dest)] = label
    return aliases


def appdata_aliases(reader):
    # An additional bind can expose all or part of appdata a second time.
    # Include nested binds such as a dump directory on a separate disk.
    protected = {
        target: info
        for target, info in reader.items()
        if PurePosixPath(target).is_relative_to(APPDATA)
    }
    return {APPDATA, *mount_aliases(reader, protected)}


def check_plans(plans, protected, *, seed=False):
    """Only the appdata plan receives a first-start blocker and Quiesce hooks."""
    if not isinstance(plans, list):
        raise RuntimeError("Expected a list of Backrest plans")
    seen = set()
    appdata = None
    for plan in plans:
        name = plan.get("id") if isinstance(plan, dict) else None
        if not isinstance(name, str) or not name.strip() or name in seen:
            raise RuntimeError("Set a unique nonempty ID for each Backrest plan")
        seen.add(name)
        paths = plan.get("paths", [])
        if not isinstance(paths, list) or (seed and not paths):
            raise RuntimeError("Set backup paths for each Backrest seed plan")
        sources = set()
        for value in paths:
            if not isinstance(value, str) or "\0" in value:
                raise RuntimeError("Expected absolute Backrest backup paths")
            source = PurePosixPath(value)
            if source.anchor != "/" or ".." in source.parts:
                raise RuntimeError("Expected absolute backup paths without '..'")
            sources.add(source)
        if name == "appdata":
            if APPDATA not in sources:
                raise RuntimeError(f"The appdata plan must include {APPDATA}")
            appdata = plan
        elif any(overlaps(path, root) for path in sources for root in protected):
            raise RuntimeError("Only the appdata plan may back up the appdata tree")
        if seed:
            for key in ("daily", "weekly", "monthly"):
                value = plan.get(key, 0)
                if type(value) is not int or value < 0:
                    raise RuntimeError(f"Set Backrest {key} to a nonnegative integer")
    return appdata


def check_seed(settings):
    seed = settings.get("backrest_seed")
    if not isinstance(seed, dict):
        raise RuntimeError("Set backrest_seed for the Backrest profile")
    values = settings["backrest"]
    reader = {
        target: {"Source": source}
        for source, target in settings.get("backrest_mounts", {}).items()
    }
    for target, key in BASE_MOUNTS.items():
        reader[target] = {"Source": values[key]}
    checkout = PurePosixPath("/") / settings["deploy_path"].lstrip("/") / "backrest"
    for target, directory in CHECKOUT_MOUNTS.items():
        reader[target] = {"Source": checkout / directory}
    check_plans(seed.get("plans"), appdata_aliases(reader), seed=True)
