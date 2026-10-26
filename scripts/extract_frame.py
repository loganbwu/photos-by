#!/usr/bin/env python3
"""Extract a single frame from every MP4 in one or more folders.

For each .mp4 directly inside each <folder>, writes frame number FRAME
(1-based, default 30) as a PNG named after the video (e.g. "01_nikki.mp4" ->
"01_nikki.png") into the output folder. The output folder is flat, so videos
with the same name in different input folders will overwrite each other.

Usage: python3 extract_frame.py <folder> [<folder> ...] -o <output_folder> [--frame N]
"""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path


def extract_frame(video: Path, dest: Path, frame: int) -> bool:
    # select uses 0-based frame indices, so frame N is n == N-1.
    result = subprocess.run(
        ['ffmpeg', '-v', 'error', '-y', '-i', str(video),
         '-vf', f'select=eq(n\\,{frame - 1})', '-frames:v', '1', str(dest)],
        capture_output=True, text=True)
    return result.returncode == 0 and dest.exists()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('folders', type=Path, nargs='+', help='Folders containing MP4s')
    parser.add_argument('-o', '--output', type=Path, required=True, help='Destination folder')
    parser.add_argument('--frame', type=int, default=30, help='1-based frame number (default: 30)')
    return parser


def main():
    args = build_parser().parse_args()

    if not shutil.which('ffmpeg'):
        print("ffmpeg not found on PATH. Install with: brew install ffmpeg")
        sys.exit(1)

    output_folder = args.output.expanduser().resolve()
    output_folder.mkdir(parents=True, exist_ok=True)

    written = failed = 0
    for folder in args.folders:
        folder = folder.expanduser().resolve()
        if not folder.is_dir():
            print(f"Folder does not exist: {folder}")
            sys.exit(1)

        videos = sorted(p for p in folder.iterdir()
                        if p.is_file() and p.suffix.lower() == '.mp4' and not p.name.startswith('.'))
        print(f"{len(videos)} MP4(s) in {folder}")

        for video in videos:
            dest = output_folder / f"{video.stem}.png"
            if extract_frame(video, dest, args.frame):
                print(f"  {video.name}  ->  {dest.name}")
                written += 1
            else:
                print(f"  FAILED: {video.name}")
                failed += 1

    print(f"\nDone: {written} frame(s) written to {output_folder}")
    if failed:
        print(f"  ({failed} video(s) failed)")


if __name__ == "__main__":
    main()
