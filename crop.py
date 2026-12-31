import os
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import psutil
from PIL import Image

from progress import Progress


def work(line, folder, complete):
    fields = line.rstrip("\n").split(" ", 5)
    path = folder / fields[5]
    x, y, width, height = map(int, fields[:4])
    try:
        with Image.open(path) as source:
            cropped = source.convert("RGB").crop((x, y, x + width, y + height))
    except OSError:
        # The game writes screenshots while this pass is running. Once it
        # has written done.txt, a missing or damaged file is a real error.
        if complete:
            raise
        return line

    # These are temporary inputs to ref/zoom. A low PNG compression level
    # keeps identical pixels and avoids spending CPU on a short-lived file.
    cropped.save(path, compress_level=1)
    return None


def crop(outFolder, timestamp, surface, daytime, basePath=None, args: Namespace = Namespace(), checkGame=None):
    psutil.Process(os.getpid()).nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)

    base = basePath or Path(__file__, "..", "..", "..", "script-output", "FactorioMaps").resolve()
    imagePath = Path(base, outFolder, "Images")
    folder = imagePath / timestamp / surface / daytime
    datapath = folder / "crop.txt"
    while not datapath.exists():
        if checkGame:
            checkGame()
        time.sleep(1)

    bar = Progress("crop")
    with datapath.open("r", encoding="utf-8") as data:
        if data.readline().rstrip("\n") != "v2":
            raise ValueError(f"Unrecognised crop list: {datapath}")
        files = list(data)

    originalSize = len(files)
    doneSize = 0
    with ThreadPoolExecutor(max_workers=args.cropthreads or args.maxthreads) as pool:
        while files:
            worker = partial(work, folder=imagePath, complete=(folder / "done.txt").is_file())
            retry = []
            for pending in pool.map(worker, files):
                if pending is None:
                    doneSize += 1
                    bar.update(doneSize / originalSize)
                else:
                    retry.append(pending)
            files = retry
            if files:
                if checkGame and not (folder / "done.txt").is_file():
                    checkGame()
                time.sleep(1)
    bar.done()
