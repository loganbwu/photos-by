"""Shared helpers for denoise_videos.py and compress_videos.py, including the
batch runner that encodes a list of jobs with HandBrakeCLI behind a live,
self-updating file table.

The table lists every file (by its path relative to the input folder, so
same-named files in different subfolders stay distinguishable) with its
status. The file currently encoding gets a progress bar with its fps,
elapsed time and time left; queued files show an estimated encode time.

Estimates come from throughput measured during the run itself (the finished
files plus the one in progress), expressed as pixels per second (width x
height x frames / seconds), so a rate learned on one file carries over to
files of a different length. Files at a resolution already seen use that
resolution's rate; others fall back to the overall rate. No estimates are
shown until the first file has run for a little while. The footer sums the
remaining estimates into a total and a clock time for when the run should
finish.

When stdout isn't a terminal (piped or redirected to a log), the table is
replaced with one plain line per file started/finished.
"""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

VIDEO_EXTS = {'.mp4', '.mov', '.m4v', '.avi', '.mkv', '.mts', '.m2ts', '.wmv', '.flv', '.webm'}


def require_tools() -> None:
    if not shutil.which('HandBrakeCLI'):
        print("HandBrakeCLI not found on PATH. Install with: brew install handbrake")
        sys.exit(1)
    if not shutil.which('ffprobe'):
        print("ffprobe not found on PATH. Install with: brew install ffmpeg")
        sys.exit(1)


def already_processed(path: Path) -> bool:
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format_tags=encoder',
         '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
        capture_output=True, text=True)
    return bool(result.stdout.strip())


def discover_videos(folder: Path, exclude_suffix: str | None = None) -> list[Path]:
    """Recursively find video files under folder, smallest first."""
    files = [
        p for p in folder.rglob('*')
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS
        and not (exclude_suffix and p.stem.endswith(exclude_suffix))
    ]
    return sorted(files, key=lambda p: p.stat().st_size)


def swap_in(working_path: Path, final_path: Path, source: Path) -> None:
    """Replace final_path with working_path, then remove source — unless source
    and final_path are the same file on disk. Checked via the filesystem
    (Path.samefile), not by comparing path strings: on a case-insensitive
    filesystem (the macOS default), a source like GX016273.MP4 and a
    final_path of GX016273.mp4 are the same file even though the strings
    differ, and unlinking "source" after the replace would delete the
    just-written output instead of a leftover original.
    """
    same_file = final_path.exists() and source.exists() and final_path.samefile(source)
    working_path.replace(final_path)
    if not same_file:
        source.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Media info
# --------------------------------------------------------------------------

@dataclass
class MediaInfo:
    width: int
    height: int
    duration: float  # seconds
    frames: int

    @property
    def work(self) -> float:
        """Total pixels to encode — the unit throughput is measured in."""
        return self.width * self.height * self.frames

    @property
    def res_label(self) -> str:
        short = min(self.width, self.height)
        return '4K' if 2100 <= short <= 2200 else f'{short}p'


def probe(path: Path) -> MediaInfo | None:
    result = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
         '-show_entries', 'stream=width,height,avg_frame_rate,nb_frames:format=duration',
         '-of', 'json', str(path)],
        capture_output=True, text=True)
    try:
        data = json.loads(result.stdout)
        stream = data['streams'][0]
        duration = float(data['format']['duration'])
        num, den = (float(x) for x in stream['avg_frame_rate'].split('/'))
        nb_frames = str(stream.get('nb_frames', ''))
        frames = int(nb_frames) if nb_frames.isdigit() else round(duration * num / den)
        return MediaInfo(int(stream['width']), int(stream['height']), duration, frames)
    except (ValueError, KeyError, IndexError, ZeroDivisionError):
        return None


def output_complete(output: Path, source: Path) -> bool:
    """True if output looks like a finished encode of source: ffprobe can read
    it, and its duration matches the source's (within 2%, or 1s for short clips).
    An interrupted MP4/MOV encode is unreadable (its index is only written at
    the end); an interrupted MKV/WebM can be readable but comes up short.
    """
    out_info = probe(output)
    if out_info is None:
        return False
    src_info = probe(source)
    if src_info is None:
        return True  # can't compare; readable is the best we can check
    return abs(out_info.duration - src_info.duration) <= max(1.0, src_info.duration * 0.02)


# --------------------------------------------------------------------------
# Jobs
# --------------------------------------------------------------------------

@dataclass(eq=False)  # identity semantics: used as a dict key
class Job:
    source: Path
    final_path: Path
    label: str                      # path shown in the table (relative to the input folder)
    size: int = 0                   # source size in bytes
    info: MediaInfo | None = None
    status: str = 'queued'          # queued | skipped | running | done | failed | interrupted
    note: str = ''                  # skip reason, or why a queued file is being redone
    started: float | None = None
    elapsed: float = 0.0            # seconds spent encoding (live while running)
    pct: float = 0.0                # 0-100, while running
    fps: float | None = None
    avg_fps: float | None = None
    out_size: int | None = None

    def __post_init__(self):
        if not self.size and self.source.exists():
            self.size = self.source.stat().st_size


def make_label(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


# --------------------------------------------------------------------------
# Time estimation
# --------------------------------------------------------------------------

MIN_SAMPLE_SECONDS = 20   # how long a file must run before its rate is trusted
MIN_SAMPLE_PCT = 0.5


def _samples(jobs: list[Job]) -> list[tuple[Job, float, float]]:
    """(job, pixels encoded, seconds) for every finished/in-progress job with media info."""
    out = []
    for j in jobs:
        if not j.info:
            continue
        if j.status == 'done' and j.elapsed > 0:
            out.append((j, j.info.work, j.elapsed))
        elif j.status == 'running' and j.elapsed >= MIN_SAMPLE_SECONDS and j.pct >= MIN_SAMPLE_PCT:
            out.append((j, j.info.work * j.pct / 100, j.elapsed))
    return out


def estimate_seconds(job: Job, jobs: list[Job]) -> float | None:
    """Estimated total encode time for a not-yet-started job."""
    if not job.info:
        return None
    samples = _samples(jobs)
    same_res = [s for s in samples
                if (s[0].info.width, s[0].info.height) == (job.info.width, job.info.height)]
    pool = same_res or samples
    work, secs = sum(s[1] for s in pool), sum(s[2] for s in pool)
    if not secs or not work:
        return None
    return job.info.work / (work / secs)


def remaining_seconds(job: Job, jobs: list[Job]) -> float | None:
    if job.status == 'running':
        if job.pct >= MIN_SAMPLE_PCT and job.elapsed >= MIN_SAMPLE_SECONDS:
            return job.elapsed * (100 - job.pct) / job.pct
        est = estimate_seconds(job, jobs)
        return max(est - job.elapsed, 0) if est is not None else None
    if job.status == 'queued':
        return estimate_seconds(job, jobs)
    return 0.0


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return '?'
    s = int(round(seconds))
    if s < 60:
        return f'{s}s'
    m, s = divmod(s, 60)
    if m < 60:
        return f'{m}m{s:02d}s'
    h, m = divmod(m, 60)
    return f'{h}h{m:02d}m'


def fmt_clock(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def fmt_size(n: int) -> str:
    mb = n / 1_048_576
    return f'{mb / 1024:.1f} GB' if mb >= 1024 else f'{mb:.0f} MB'


def truncate_left(text: str, width: int) -> str:
    """Shorten from the left so the file name (the end) stays visible."""
    if len(text) <= width:
        return text
    return '…' + text[-(width - 1):] if width > 1 else text[:width]


def progress_bar(pct: float, width: int) -> str:
    partials = ' ▏▎▍▌▋▊▉'
    filled = max(0.0, min(pct, 100.0)) / 100 * width
    full = int(filled)
    bar = '█' * full
    if full < width:
        bar += partials[int((filled - full) * 8)]
        bar += '░' * (width - full - 1)
    return bar


# --------------------------------------------------------------------------
# Display
# --------------------------------------------------------------------------

GREEN, RED, YELLOW, CYAN, DIM, BOLD, RESET = (
    '\x1b[32m', '\x1b[31m', '\x1b[33m', '\x1b[36m', '\x1b[2m', '\x1b[1m', '\x1b[0m')
ICONS = {'queued': ('·', DIM), 'skipped': ('-', DIM), 'running': ('▶', CYAN),
         'done': ('✓', GREEN), 'failed': ('✗', RED), 'interrupted': ('✗', YELLOW)}


class Display:
    def __init__(self, title: str, jobs: list[Job]):
        self.title = title.replace(str(Path.home()), '~')
        self.jobs = jobs
        self.tty = sys.stdout.isatty()
        self.run_started = time.monotonic()
        self._lines_drawn = 0
        self._lock = threading.Lock()
        if self.tty:
            sys.stdout.write('\x1b[?25l')  # hide cursor
        else:
            print(title)
            for i, j in enumerate(jobs, 1):
                print(f'  {i}. {j.label}  ({fmt_size(j.size)})'
                      + (f'  skipped: {j.note}' if j.status == 'skipped'
                         else f'  ({j.note})' if j.note else ''))
            print(flush=True)

    # -- public ---------------------------------------------------------

    def render(self) -> None:
        if not self.tty:
            return
        with self._lock:
            lines = self._build()
            out = []
            if self._lines_drawn:
                out.append(f'\x1b[{self._lines_drawn}F')  # up to the first line we drew
            out.extend(f'\x1b[2K{line}\n' for line in lines)
            out.append('\x1b[J')  # clear anything left below
            sys.stdout.write(''.join(out))
            sys.stdout.flush()
            self._lines_drawn = len(lines)

    def log(self, text: str) -> None:
        """Print text above the table (which is redrawn below it)."""
        if self.tty:
            with self._lock:
                if self._lines_drawn:
                    sys.stdout.write(f'\x1b[{self._lines_drawn}F\x1b[J')
                self._lines_drawn = 0
                sys.stdout.write(text.rstrip('\n') + '\n')
            self.render()
        else:
            print(text.rstrip('\n'), flush=True)

    def event(self, job: Job) -> None:
        """Called when a job starts or finishes; prints a line in plain mode."""
        if self.tty:
            self.render()
            return
        n = self.jobs.index(job) + 1
        prefix = f'[{n}/{len(self.jobs)}] {job.label}'
        if job.status == 'running':
            est = estimate_seconds(job, self.jobs)
            extra = f', est {fmt_duration(est)}' if est is not None else ''
            print(f'{prefix}: encoding ({fmt_size(job.size)}{extra})', flush=True)
        else:
            print(f'{prefix}: {self._status_text(job)}', flush=True)

    def close(self) -> None:
        if self.tty:
            self.render()
            sys.stdout.write('\x1b[?25h')  # show cursor
            sys.stdout.flush()

    # -- layout ---------------------------------------------------------

    def _status_text(self, job: Job) -> str:
        if job.status == 'skipped':
            return f'skipped: {job.note}'
        if job.status == 'done':
            text = f'done in {fmt_duration(job.elapsed)}'
            if job.out_size is not None:
                change = (job.out_size / job.size - 1) * 100 if job.size else 0
                text += f' → {fmt_size(job.out_size)} ({change:+.0f}%)'
            return text
        if job.status == 'failed':
            return f'FAILED after {fmt_duration(job.elapsed)} (log above)'
        if job.status == 'interrupted':
            return f'interrupted after {fmt_duration(job.elapsed)}'
        if job.status == 'queued':
            est = estimate_seconds(job, self.jobs)
            text = f'~{fmt_duration(est)}' if est is not None else 'queued'
            return f'{text} ({job.note})' if job.note else text
        return ''

    def _build(self) -> list[str]:
        cols, rows = shutil.get_terminal_size((100, 30))
        cols = max(cols - 1, 40)  # never write into the last column (avoids auto-wrap)
        jobs = self.jobs

        meta = {j: (fmt_size(j.size),
                    j.info.res_label if j.info else '',
                    fmt_clock(j.info.duration) if j.info else '') for j in jobs}
        size_w = max((len(m[0]) for m in meta.values()), default=0)
        res_w = max((len(m[1]) for m in meta.values()), default=0)
        dur_w = max((len(m[2]) for m in meta.values()), default=0)
        name_w = min(max((len(j.label) for j in jobs), default=10), max(cols * 2 // 5, 16))

        lines = [truncate_left(self.title, cols)]

        # Window the list if it won't fit on screen, keeping the current file in view.
        avail = max(rows - 4, 3)
        visible = list(range(len(jobs)))
        hidden_before = hidden_after = 0
        if len(jobs) > avail:
            slots = avail - 2
            cur = next((i for i, j in enumerate(jobs) if j.status in ('running', 'queued')),
                       len(jobs) - 1)
            start = max(0, min(cur - slots // 3, len(jobs) - slots))
            visible = list(range(start, start + slots))
            hidden_before, hidden_after = start, len(jobs) - start - slots

        if hidden_before:
            lines.append(f'{DIM}  … {hidden_before} earlier file(s){RESET}')
        for i in visible:
            j = jobs[i]
            size, res, dur = meta[j]
            icon, color = ICONS[j.status]
            left = (f'{truncate_left(j.label, name_w):<{name_w}}  {size:>{size_w}}'
                    f'  {res:<{res_w}}  {dur:>{dur_w}}  ')
            room = cols - 2 - len(left)
            if j.status == 'running':
                right = self._running_text(j, room)
            else:
                right = self._status_text(j)
            body = (left + right)[:cols - 2]
            if j.status in ('queued', 'skipped'):
                lines.append(f'{color}{icon} {body}{RESET}')
            elif j.status == 'running':
                lines.append(f'{color}{icon}{RESET} {BOLD}{body}{RESET}')
            else:
                lines.append(f'{color}{icon}{RESET} {body}')
        if hidden_after:
            lines.append(f'{DIM}  … {hidden_after} more file(s){RESET}')

        lines.append(truncate_left(self._footer(), cols))
        return lines

    def _running_text(self, job: Job, room: int) -> str:
        if not job.pct and job.elapsed < 5 and job.fps is None:
            return f'starting… {fmt_duration(job.elapsed)}'
        info = f' {job.pct:5.1f}%'
        if job.avg_fps:
            info += f'  {job.avg_fps:.1f} fps'
        info += f'  {fmt_duration(job.elapsed)} elapsed'
        info += f'  {fmt_duration(remaining_seconds(job, self.jobs))} left'
        bar_w = max(min(room - len(info), 40), 0)
        if bar_w < 8:
            return info.strip()
        return progress_bar(job.pct, bar_w) + info

    def _footer(self) -> str:
        jobs = self.jobs
        todo = [j for j in jobs if j.status not in ('skipped',)]
        finished = [j for j in todo if j.status in ('done', 'failed', 'interrupted')]
        parts = [f'{len(finished)}/{len(todo)} file(s) done']
        skipped = len(jobs) - len(todo)
        if skipped:
            parts.append(f'{skipped} skipped')
        parts.append(f'elapsed {fmt_duration(time.monotonic() - self.run_started)}')

        pending = [j for j in todo if j.status in ('running', 'queued')]
        if pending:
            rems = [remaining_seconds(j, jobs) for j in pending]
            known = [r for r in rems if r is not None]
            if not known:
                parts.append('remaining: estimating…')
            else:
                total = sum(known)
                approx = '≥' if len(known) < len(rems) else '~'
                finish = datetime.now() + timedelta(seconds=total)
                fmt = '%H:%M' if total < 20 * 3600 else '%a %H:%M'
                parts.append(f'{approx}{fmt_duration(total)} remaining (finish {approx}{finish.strftime(fmt)})')
        return '  ' + ' · '.join(parts)


# --------------------------------------------------------------------------
# Encoding
# --------------------------------------------------------------------------

_PROGRESS_RE = re.compile(
    r'Encoding: task (\d+) of (\d+), ([\d.]+) %'
    r'(?: \(([\d.]+) fps, avg ([\d.]+) fps, ETA \d+h\d+m\d+s\))?')


def run_handbrake(cmd: list[str], dest: Path, job: Job, display: Display) -> bool:
    """Run a HandBrakeCLI command, feeding its "Encoding: ..." progress (stdout)
    into job and redrawing the display. Its scan/title logging (stderr) is
    noisy, so it's captured and only printed if the encode fails.
    """
    with tempfile.TemporaryFile('w+') as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err,
                                text=True, bufsize=1)

        def read_progress():
            for line in proc.stdout:  # HandBrake ends progress lines with \r; text mode splits on it
                m = _PROGRESS_RE.search(line)
                if not m:
                    continue
                task, ntasks, pct = int(m[1]), int(m[2]), float(m[3])
                job.pct = ((task - 1) * 100 + pct) / ntasks
                if m[4]:
                    job.fps, job.avg_fps = float(m[4]), float(m[5])

        reader = threading.Thread(target=read_progress, daemon=True)
        reader.start()
        try:
            while proc.poll() is None:
                job.elapsed = time.monotonic() - job.started
                display.render()
                time.sleep(0.5)
        except KeyboardInterrupt:
            proc.terminate()
            proc.wait()
            raise
        finally:
            reader.join(timeout=2)
            job.elapsed = time.monotonic() - job.started

        ok = proc.returncode == 0 and dest.exists() and dest.stat().st_size > 0
        if not ok:
            err.seek(0)
            display.log(f'--- HandBrakeCLI log for {job.label} ---\n{err.read()}')
        return ok


def run_batch(title: str, jobs: list[Job], build_cmd: Callable[[Path, Path], list[str]],
              overwrite: bool, tmp_tag: str, verb_past: str) -> None:
    """Encode every queued job in order behind a live table, then print a summary
    and exit non-zero if anything failed. build_cmd(source, dest) returns the
    HandBrakeCLI command line. With overwrite, each job is encoded to a hidden
    temp file next to its source and swapped in on success.
    """
    queued = [j for j in jobs if j.status == 'queued']
    for j in queued:
        j.info = probe(j.source)

    display = Display(title, jobs)
    current: tuple[Job, Path] | None = None
    try:
        display.render()
        for job in queued:
            job.final_path.parent.mkdir(parents=True, exist_ok=True)
            working = (job.source.with_name(f'.{job.source.stem}.{tmp_tag}.tmp{job.final_path.suffix}')
                       if overwrite else job.final_path)
            current = (job, working)
            job.status, job.started = 'running', time.monotonic()
            display.event(job)

            ok = run_handbrake(build_cmd(job.source, working), working, job, display)
            if ok:
                if overwrite:
                    swap_in(working, job.final_path, job.source)
                job.out_size = job.final_path.stat().st_size
                job.status = 'done'
            else:
                working.unlink(missing_ok=True)
                job.status = 'failed'
            current = None
            display.event(job)
    except KeyboardInterrupt:
        if current:
            job, working = current
            job.status = 'interrupted'
            working.unlink(missing_ok=True)  # don't leave a partial output that looks finished
    finally:
        display.close()

    done = sum(j.status == 'done' for j in jobs)
    failed = sum(j.status == 'failed' for j in jobs)
    skipped = sum(j.status == 'skipped' for j in jobs)
    if any(j.status == 'interrupted' for j in jobs):
        print(f'\nInterrupted: {done} {verb_past}, {failed} failed, {skipped} skipped '
              f'(partial output removed).')
        sys.exit(130)
    if not queued:
        print('\nNothing to do.')
        return
    print(f'\nDone: {done} {verb_past}, {failed} failed, {skipped} skipped.')
    if failed:
        sys.exit(1)
