import json
import multiprocessing as mp
from argparse import Namespace
from collections import deque, namedtuple
from concurrent.futures import ThreadPoolExecutor
from itertools import groupby
import os
from pathlib import Path
from sys import platform as _platform

import numpy
import psutil
from PIL import Image
from turbojpeg import TurboJPEG, TJPF_RGB

from progress import Progress

DEFAULTQUALITY = 80

EXT = ".png"
OUTEXT = ".jpg"
THUMBNAILEXT = ".png"

BACKGROUNDCOLOR = (27, 45, 51)

MINRENDERBOXSIZE = 8


# the bundled libraries are 64 bit x86, fall back to a system libturbojpeg elsewhere
# (macOS, and linux on anything that is not x86-64).
def loadTurboJpeg():
    def bundled(name):
        path = Path(__file__, "..", "mozjpeg", name).resolve()
        return path.as_posix() if path.is_file() else None

    if os.name == "nt":
        candidates = [bundled("turbojpeg.dll")]
    elif _platform == "darwin":
        candidates = [
            "/opt/homebrew/opt/jpeg-turbo/lib/libturbojpeg.dylib",
            "/usr/local/opt/jpeg-turbo/lib/libturbojpeg.dylib",
        ]
    else:
        candidates = [
            bundled("libturbojpeg.so"),
            "/usr/lib/x86_64-linux-gnu/libturbojpeg.so.0",
            "/usr/lib/aarch64-linux-gnu/libturbojpeg.so.0",
            "/usr/lib64/libturbojpeg.so.0",
        ]
    candidates.append(None)  # None = let PyTurboJPEG search the default locations

    for libPath in candidates:
        if libPath is None or Path(libPath).is_file() or not Path(libPath).parent.exists():
            try:
                return TurboJPEG(libPath)
            except (OSError, RuntimeError):
                continue
    hint = "brew install jpeg-turbo" if _platform == "darwin" else "install the libturbojpeg package"
    raise RuntimeError(f"libturbojpeg could not be loaded. Try: {hint}")

jpeg = loadTurboJpeg()


# Renderbox workers use mp.Process without a start method, so
# they fork on linux and spawn everywhere else. A module level setting would be
# inherited in the first case and silently reset to its default in the second —
# producing a valid jpeg at the wrong size, on some platforms only. Encode
# settings therefore travel in the pickled arguments, never as global state.
EncodeSettings = namedtuple("EncodeSettings", ("quality", "noCompress"))


def encodeSettings(args: Namespace):
    return EncodeSettings(
        quality=getattr(args, "quality", DEFAULTQUALITY),
        noCompress=getattr(args, "no_compress", False),
    )


def saveCompress(img, path: Path, settings: EncodeSettings):
    if settings.noCompress:  # do not waste any time compressing the image
        return img.save(path, subsampling=0, quality=100)

    path.write_bytes(jpeg.encode(numpy.asarray(img), pixel_format=TJPF_RGB, quality=settings.quality))


def simpleZoom(workQueue, settings: EncodeSettings):
    for (folder, start, stop, filename) in workQueue:
        path = Path(folder, str(start), filename)
        img = Image.open(path.with_suffix(EXT), mode="r").convert("RGB")
        if OUTEXT != EXT:
            saveCompress(img, path.with_suffix(OUTEXT), settings)
            path.with_suffix(EXT).unlink()

        for z in range(start - 1, stop - 1, -1):
            if img.size[0] >= MINRENDERBOXSIZE * 2 and img.size[1] >= MINRENDERBOXSIZE * 2:
                img = img.resize((img.size[0] // 2, img.size[1] // 2), Image.Resampling.LANCZOS)
            zFolder = Path(folder, str(z))
            if not zFolder.exists():
                zFolder.mkdir(parents=True)
            saveCompress(img, Path(zFolder, filename).with_suffix(OUTEXT), settings)


def zoomRenderboxes(daytimeSurfaces, toppath, timestamp, subpath, args):
    with Path(toppath, "mapInfo.json").open("r+", encoding="utf-8") as mapInfoFile:
        mapInfo = json.load(mapInfoFile)

        outFile = Path(toppath, "mapInfo.out.json")
        if outFile.exists():
            with outFile.open("r", encoding="utf-8") as mapInfoOutFile:
                outInfo = json.load(mapInfoOutFile)
        else:
            outInfo = {"maps": {}}

        mapLayer = None
        mapIndex = None

        for i, m in enumerate(mapInfo["maps"]):
            if m["path"] == timestamp:
                mapLayer = m
                mapIndex = str(i)

        if not mapLayer or not mapIndex:
            raise Exception("mapLayer or mapIndex missing")

        if mapIndex not in outInfo["maps"]:
            outInfo["maps"][mapIndex] = {"surfaces": {}}

        zoomWork = set()
        for daytime, activeSurfaces in daytimeSurfaces.items():
            surfaceZoomLevels = {}
            for surfaceName in activeSurfaces:
                surfaceZoomLevels[surfaceName] = (
                    mapLayer["surfaces"][surfaceName]["zoom"]["max"]
                    - mapLayer["surfaces"][surfaceName]["zoom"]["min"]
                )

            for surfaceName, surface in mapLayer["surfaces"].items():
                if "links" in surface:

                    if surfaceName not in outInfo["maps"][mapIndex]["surfaces"]:
                        outInfo["maps"][mapIndex]["surfaces"][surfaceName] = {}
                    if "links" not in outInfo["maps"][mapIndex]["surfaces"][surfaceName]:
                        outInfo["maps"][mapIndex]["surfaces"][surfaceName]["links"] = []

                    for linkIndex, link in enumerate(surface["links"]):
                        if link["type"] == "link_renderbox_area" and "zoom" in link:
                            totalZoomLevelsRequired = 0
                            for zoomSurface, zoomLevel in link["maxZoomFromSurfaces"].items():
                                if zoomSurface in surfaceZoomLevels:
                                    totalZoomLevelsRequired = max(
                                        totalZoomLevelsRequired,
                                        zoomLevel + surfaceZoomLevels[zoomSurface],
                                    )

                            if not outInfo["maps"][mapIndex]["surfaces"][surfaceName]["links"][linkIndex]:
                                outInfo["maps"][mapIndex]["surfaces"][surfaceName]["links"][linkIndex] = {}
                            if "zoom" not in outInfo["maps"][mapIndex]["surfaces"][surfaceName]["links"][linkIndex]:
                                outInfo["maps"][mapIndex]["surfaces"][surfaceName]["links"][linkIndex]["zoom"] = {}

                            link["zoom"]["min"] = link["zoom"]["max"] - totalZoomLevelsRequired
                            outInfo["maps"][mapIndex]["surfaces"][surfaceName]["links"][linkIndex]["zoom"]["min"] = link["zoom"]["min"]

                            # an assumption is made that the total zoom levels required doesnt change between snapshots.
                            if (link if "path" in link else outInfo["maps"][mapIndex]["surfaces"][surfaceName]["links"][linkIndex])["path"] == timestamp:
                                zoomWork.add(
                                    (
                                        Path(
                                            subpath,
                                            mapLayer["path"],
                                            link["toSurface"],
                                            daytime if link["daynight"] else "day",
                                            "renderboxes",
                                        ).resolve(),
                                        link["zoom"]["max"],
                                        link["zoom"]["min"],
                                        link["filename"],
                                    )
                                )

        with outFile.open("w", encoding="utf-8") as mapInfoOutFile:
            json.dump(outInfo, mapInfoOutFile)
            mapInfoOutFile.truncate()

    maxthreads = args.zoomthreads if args.zoomthreads else args.maxthreads
    processes = []
    zoomWork = list(zoomWork)
    for i in range(0, min(maxthreads, len(zoomWork))):
        p = mp.Process(target=simpleZoom, args=(zoomWork[i::maxthreads], encodeSettings(args)))
        p.start()
        processes.append(p)
    for p in processes:
        p.join()


def parent(position):
    # Floor division also puts tiles -2 and -1 in the same parent.
    return position[0] // 2, position[1] // 2


def tileOrder(tiles, depth):
    """Walk the occupied branches depth first so siblings stay consecutive."""
    if depth <= 0:
        yield from tiles
        return
    groups = {}
    for position in tiles:
        groups.setdefault(parent(position), []).append(position)
    for position in tileOrder(groups, depth - 1):
        yield from groups[position]


def bufferedMap(pool, function, items, limit):
    # Executor.map eagerly submits the entire iterable on Python < 3.14.
    # Limit the decoded images held between levels, preserving sibling order.
    pending = deque()
    for item in items:
        pending.append(pool.submit(function, item))
        if len(pending) >= limit:
            yield pending.popleft().result()
    while pending:
        yield pending.popleft().result()


def composeTile(folders, z, x, y, size, children):
    image = Image.new("RGB", (size, size), BACKGROUNDCOLOR)
    half = size // 2
    for dx, dy in ((0, 0), (1, 0), (0, 1), (1, 1)):
        child = (2 * x + dx, 2 * y + dy)
        quadrant = children.get(child)
        if quadrant is None and len(folders) > 1:
            # ref.py removes unchanged screenshots. Fill just those holes
            # from the newest snapshot containing the child.
            relative = Path(str(z + 1), str(child[0]), str(child[1]) + OUTEXT)
            for folder in folders[1:]:
                previous = folder / relative
                if previous.is_file():
                    with Image.open(previous) as source:
                        quadrant = source.convert("RGB").resize((half, half), Image.Resampling.LANCZOS)
                    break
        if quadrant is not None:
            image.paste(quadrant, (dx * half, dy * half))
    return image


def zoomSurface(folders, minimum, maximum, thumbnailPath, workers, settings):
    bar = Progress("zoom")
    deepest = folders[0] / str(maximum)
    tiles = [(int(column.name), int(tile.stem))
             for column in deepest.iterdir() if column.is_dir()
             for tile in column.glob("*" + EXT)]
    if not tiles:
        bar.done()
        return

    x, y = tiles[0]
    with Image.open(deepest / str(x) / (str(y) + EXT)) as source:
        size = source.width

    depth = maximum - minimum
    if thumbnailPath:
        minX, maxX = min(x for x, _ in tiles), max(x for x, _ in tiles)
        minY, maxY = min(y for _, y in tiles), max(y for _, y in tiles)
        width = max(1, (maxX - minX + 1) * size >> depth)
        height = max(1, (maxY - minY + 1) * size >> depth)
        thumbnail = Image.new("RGB", (width, height), BACKGROUNDCOLOR)

    def renderLevel(z):
        """Stream lossless quadrants to the level above, writing only final JPEGs."""
        def render(item):
            (x, y), children = item
            path = folders[0] / str(z) / str(x) / str(y)
            if z == maximum:
                with Image.open(path.with_suffix(EXT)) as source:
                    image = source.convert("RGB")
            else:
                image = composeTile(folders, z, x, y, size, children)
                path.parent.mkdir(parents=True, exist_ok=True)

            saveCompress(image, path.with_suffix(OUTEXT), settings)
            if z == maximum:
                path.with_suffix(EXT).unlink()
            if z > minimum:
                image = image.resize((size // 2, size // 2), Image.Resampling.LANCZOS)
            return (x, y), image

        if z == maximum:
            jobs = ((pos, None) for pos in tileOrder(tiles, depth))
        else:
            siblings = groupby(renderLevel(z + 1), key=lambda tile: parent(tile[0]))
            jobs = ((pos, dict(group)) for pos, group in siblings)

        # Only the caller requests more work. Even a single worker never
        # waits for another job in its own pool. Prefetch less near the root.
        limit = max(2, (2 * workers) >> (maximum - z))
        for done, tile in enumerate(bufferedMap(pool, render, jobs, limit), 1):
            if z == maximum:
                bar.update(0.98 * done / len(tiles))
            yield tile

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for (x, y), image in renderLevel(minimum):
            if thumbnailPath:
                offset = (x * size + ((-minX * size) >> depth), y * size + ((-minY * size) >> depth))
                thumbnail.paste(image, offset)

    if thumbnailPath:
        thumbnail.save(thumbnailPath)
    bar.done()


def zoom(
    outFolder: Path,
    timestamp: str = None,
    surfaceReference: str = None,
    daytimeReference: str = None,
    basepath: Path = None,
    needsThumbnail: bool = True,
    args: Namespace = Namespace(),
):
    psutil.Process(os.getpid()).nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)

    workFolder = basepath if basepath else Path(__file__, "..", "..", "..", "script-output", "FactorioMaps").resolve()
    topPath = Path(workFolder, outFolder)
    imagePath = topPath / "Images"
    workers = args.zoomthreads or args.maxthreads
    with (topPath / "mapInfo.json").open(encoding="utf-8") as f:
        maps = json.load(f)["maps"]

    for index, snapshot in enumerate(maps):
        if timestamp is not None and snapshot["path"] != timestamp:
            continue
        surfaces = snapshot["surfaces"]
        for name, surface in surfaces.items():
            if surfaceReference is not None and name != surfaceReference:
                continue
            daytimes = [key for key in ("day", "night") if key in surface]
            for daytime in daytimes:
                if daytimeReference is not None and daytime != daytimeReference:
                    continue
                folders = [imagePath / str(m["path"]) / name / daytime for m in reversed(maps[:index + 1])]
                maximum = surface["zoom"]["max"]
                if (folders[0] / str(maximum - 1)).is_dir():
                    continue

                thumbnail = None
                if (needsThumbnail and index == len(maps) - 1 and daytime == daytimes[0]
                        and name == ("nauvis" if "nauvis" in surfaces else min(surfaces))):
                    thumbnail = imagePath / ("thumbnail" + THUMBNAILEXT)
                zoomSurface(folders, surface["zoom"]["min"], maximum, thumbnail, workers, encodeSettings(args))
