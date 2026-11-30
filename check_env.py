#!/usr/bin/env python3
"""check_env.py — verify the Python deps for each part of Stacks are importable.
Usage:  python3 check_env.py [--web | --pipeline | --all]   (default: --all)
Exits non-zero if any *requested* group has missing imports."""
import importlib, sys, shutil

WEB = {"fastapi": "fastapi", "uvicorn": "uvicorn", "pydantic": "pydantic", "numpy": "numpy"}
PIPELINE = {
    "numpy": "numpy", "pandas": "pandas", "scikit-learn": "sklearn",
    "essentia-tensorflow": "essentia.standard", "umap-learn": "umap", "hdbscan": "hdbscan",
    "matplotlib": "matplotlib", "spotipy": "spotipy", "pyrekordbox": "pyrekordbox",
    "yt-dlp": "yt_dlp", "requests": "requests", "mutagen": "mutagen", "rapidfuzz": "rapidfuzz",
}

def check(group_name, mods):
    print(f"\n── {group_name} ──")
    missing = []
    for pkg, mod in mods.items():
        try:
            importlib.import_module(mod)
            print(f"  ✓ {pkg}")
        except Exception as e:
            print(f"  ✗ {pkg:<20} ({type(e).__name__})")
            missing.append(pkg)
    return missing

def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else "--all"
    miss = []
    if arg in ("--web", "--all"):
        miss += check("web app", WEB)
    if arg in ("--pipeline", "--all"):
        miss += check("pipeline", PIPELINE)
        # System binaries (not pip): fpcalc fingerprints files in pipe00; ffmpeg is
        # what yt-dlp uses to convert downloads to mp3 and what the waveform
        # renderer shells out to. Missing ones fail the check like a missing import.
        for binary, hint in (("fpcalc", "sudo apt install libchromaprint-tools"),
                             ("ffmpeg", "sudo apt install ffmpeg")):
            found = shutil.which(binary)
            print(f"\n  {binary} (system binary): {'✓ found' if found else '✗ missing — ' + hint}")
            if not found:
                miss.append(binary)
    if miss:
        print(f"\n✗ missing: {', '.join(sorted(set(miss)))}")
        print("  install with the matching requirements file (web: requirements.txt, pipeline: requirements-pipeline.txt)")
        sys.exit(1)
    print("\n✓ all requested deps importable")

if __name__ == "__main__":
    main()
