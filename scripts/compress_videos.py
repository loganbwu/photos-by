#!/usr/bin/env python3
"""Compress a video, or every video in a folder (recursively), with HandBrakeCLI's
x265_10bit encoder for long-term archival, while keeping the output editable in
DaVinci Resolve — the same HandBrakeCLI settings denoise_videos.py uses, minus
the hqdn3d denoise filter.

Each file is encoded with:

    HandBrakeCLI -i input -o output -f av_mp4 -e x265_10bit \
                 --encoder-preset PRESET --encoder-profile <matches source> \
                 -q CRF --color-range full -E copy --crop-mode none

- -q (quality-based, not a target bitrate) keeps detail where it matters and
  compresses hard where it doesn't, which suits archival better than a fixed
  bitrate.
- Chroma subsampling always matches the source (4:2:0 stays 4:2:0, 4:2:2 stays
  4:2:2, etc.) — never silently downgraded. If a source's chroma can't be
  determined, it's upgraded to 4:2:2 rather than assumed to be the lower-quality
  4:2:0. Bit depth is always upgraded to 10-bit, even from 8-bit sources, since
  that reduces banding and compresses better with x265.
- Audio is passed through with -E copy, so there's no quality loss or A/V drift.

Every output is always an .mp4. By default (no output argument), a folder
input is compressed into a new sibling folder named <input>_compressed,
mirroring the input's subfolder structure; a single file is compressed
alongside itself as <name>_compress.mp4. Pass an output folder/file as a
second argument to write there instead. A file is skipped if its
corresponding output already exists and is complete (ffprobe can read it
and its duration matches the source's); an unreadable or short output, e.g.
from an interrupted run, is re-encoded. With --overwrite (mutually exclusive
with an output argument), each source file is replaced in place instead:
encoded to a temp file next to it first, then swapped in once the encode
succeeds.

Files are processed one at a time, smallest first, behind a live table of
every file: the one encoding gets a progress bar, queued ones an estimated
encode time, and the footer a total time remaining and finish time (see
video_common.py). HandBrakeCLI's own logging is suppressed unless an encode
fails. Ctrl-C stops the run and removes the partial output. Running
multiple HandBrakeCLI jobs at once was tried and dropped: a single
--encoder-preset slow x265 job already saturates every core, so concurrency
only added contention, not throughput.

When scanning a folder, files that already carry a container-level "encoder"
tag are skipped as already processed — Canon cameras (both the R line and the
Cinema line) leave this tag unset on their originals, while ffmpeg, HandBrake,
and DaVinci Resolve all stamp one in when they write a file. This mainly
matters for --overwrite, where a processed file keeps its original name and so
can't be recognised by the "output already exists" check. Pass --force to
compress everything regardless, bypassing both this check and the "output
already exists" check.

If the run looks likely to push disk usage past 90%, you'll be warned and
asked to confirm.

Usage: python3 compress_videos.py <folder-or-file> [output_folder-or-file] [--crf CRF] [--preset PRESET] [--overwrite] [--force]

Requires HandBrakeCLI and ffprobe (part of ffmpeg) on PATH
(brew install handbrake ffmpeg).
"""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

from video_common import (Job, already_processed, discover_videos, make_label,
                          output_complete, require_tools, run_batch)

DISK_WARN_PCT = 90
DEFAULT_CRF = 20
DEFAULT_PRESET = 'slow'


def get_pix_fmt(path: Path) -> str | None:
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=pix_fmt', '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
        capture_output=True, text=True)
    return result.stdout.strip() or None


def profile_for(pix_fmt: str | None) -> str:
    """Return the HandBrake --encoder-profile value that preserves the source's
    chroma subsampling while always upgrading to 10-bit. If the source's chroma
    can't be determined, upgrade to 4:2:2 rather than risk silently downgrading
    a source that might be 4:2:2 or better — better to use more space than to
    lose chroma resolution the source actually had.
    """
    if pix_fmt and '444' in pix_fmt:
        return 'main444-10'
    if pix_fmt and '422' in pix_fmt:
        return 'main422-10'
    if pix_fmt and '420' in pix_fmt:
        return 'main10'
    return 'main422-10'


def default_output_for(input_path: Path) -> Path:
    if input_path.is_dir():
        return input_path.parent / f"{input_path.name}_compressed"
    return input_path.with_name(f"{input_path.stem}_compress.mp4")


def final_path_for(video: Path, input_folder: Path, output_folder: Path, overwrite: bool) -> Path:
    if overwrite:
        # If the source is already an .mp4 (any case), keep its path untouched rather
        # than forcing the extension to lowercase: on a case-insensitive filesystem
        # (the macOS default) video.with_suffix('.mp4') on e.g. GX016273.MP4 produces
        # a Path that's textually different from the source but refers to the same
        # file on disk — process() then sees final_path != source and deletes what it
        # thinks is a leftover original, destroying the just-written output instead.
        return video if video.suffix.lower() == '.mp4' else video.with_suffix('.mp4')
    return output_folder / video.relative_to(input_folder).with_suffix('.mp4')


def disk_usage_pct(folder: Path, extra_bytes: int) -> float:
    usage = shutil.disk_usage(folder)
    return (usage.used + extra_bytes) / usage.total * 100


def confirm_disk_space(output_folder: Path, jobs: list[tuple[Path, Path]]) -> None:
    # CRF-based encoding has no predictable target size, so fall back to
    # assuming each output is roughly the size of its source (a conservative
    # over-estimate for archival compression, which should shrink most files).
    peak_extra = sum(source.stat().st_size for source, _ in jobs)

    projected = disk_usage_pct(output_folder, peak_extra)
    if projected <= DISK_WARN_PCT:
        return

    print(f"\nWARNING: this run is projected to push disk usage to about {projected:.0f}% "
          f"(threshold {DISK_WARN_PCT}%).")
    answer = input("Continue anyway? [y/N]: ").strip().lower()
    if answer != 'y':
        print("Aborted.")
        sys.exit(1)


def compress_cmd(source: Path, dest: Path, crf: int, preset: str) -> list[str]:
    return ['HandBrakeCLI', '-i', str(source), '-o', str(dest),
            '-f', 'av_mp4', '-e', 'x265_10bit',
            '--encoder-preset', preset, '--encoder-profile', profile_for(get_pix_fmt(source)),
            '-q', str(crf), '--color-range', 'full', '-E', 'copy', '--crop-mode', 'none']


def run(input_path: Path, output: Path | None, crf: int, preset: str,
        overwrite: bool, force: bool) -> None:
    require_tools()

    # Only skip already-processed files when scanning a folder — a single
    # file passed explicitly is compressed regardless of its encoder tag.
    if input_path.is_file():
        final_path = final_path_for(input_path, input_path.parent, None, True) if overwrite else output
        candidates = [(input_path, final_path, False)]
        root = input_path.parent
    else:
        if not overwrite:
            output.mkdir(parents=True, exist_ok=True)
        files = discover_videos(input_path)
        print(f"Checking {len(files)} video file(s)…", flush=True)
        candidates = [(f, final_path_for(f, input_path, output, overwrite), True) for f in files]
        root = input_path

    jobs = []
    for video, final_path, check_processed in candidates:
        job = Job(video, final_path, make_label(video, root))
        if not force and not overwrite and final_path.exists():
            if output_complete(final_path, video):
                job.status, job.note = 'skipped', 'already compressed'
            else:
                job.note = 'replacing incomplete output'
        elif not force and check_processed and already_processed(video):
            job.status, job.note = 'skipped', 'already processed (has encoder tag)'
        jobs.append(job)

    to_do = [(j.source, j.final_path) for j in jobs if j.status == 'queued']
    if to_do:
        if overwrite:
            check_dir = input_path if input_path.is_dir() else input_path.parent
        else:
            check_dir = output if input_path.is_dir() else output.parent
        confirm_disk_space(check_dir, to_do)

    title = f"Compressing {len(jobs)} file(s) from {input_path} (smallest first)"
    run_batch(title, jobs, lambda src, dest: compress_cmd(src, dest, crf, preset),
              overwrite, tmp_tag='compressing', verb_past='compressed')


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('input', type=Path,
                        help='A single video file, or a folder to recursively scan for video files')
    parser.add_argument('output', type=Path, nargs='?', default=None,
                        help='If input is a folder: folder to write compressed videos into, '
                             'mirroring the input\'s subfolder structure (always as .mp4); created '
                             'if it doesn\'t exist. Default: <input>_compressed alongside the input '
                             'folder. If input is a single file: the exact output file path to '
                             'write to. Default: <name>_compress.mp4 alongside the source file.')
    parser.add_argument('--crf', type=int, default=DEFAULT_CRF,
                        help=f'HandBrake constant-quality value for -q; lower is higher quality '
                             f'(default: {DEFAULT_CRF})')
    parser.add_argument('--preset', default=DEFAULT_PRESET,
                        help=f'HandBrake encoder preset, trading encode time for compression '
                             f'efficiency (default: {DEFAULT_PRESET})')
    parser.add_argument('--overwrite', action='store_true',
                        help='Replace each source file in place instead of writing a compressed '
                             'copy elsewhere. Cannot be combined with an output folder/file.')
    parser.add_argument('--force', action='store_true',
                        help='Compress every matching file even if it looks already done — '
                             'skips both the "output already exists" check and the '
                             '"already has an encoder tag" check.')
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.output is not None and args.overwrite:
        parser.error("argument output: not allowed with argument --overwrite")

    input_path = args.input.expanduser().resolve()
    if not input_path.exists():
        print(f"Path does not exist: {input_path}")
        sys.exit(1)

    if args.overwrite:
        output = None
    elif args.output is not None:
        output = args.output.expanduser().resolve()
        if input_path.is_file() and output.is_dir():
            parser.error(f"argument output: {output} is a directory, but input is a single file — "
                          "pass the exact output file path instead")
    else:
        output = default_output_for(input_path)

    run(input_path, output, args.crf, args.preset, args.overwrite, args.force)


if __name__ == '__main__':
    main()
