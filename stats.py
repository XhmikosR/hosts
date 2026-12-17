#!/usr/bin/env python3

# Rebuilds the domain count history files and their graphs.
#
# base:    stats.out from readmeData.json at every tag, and
#          hosts_file_size_history.png
# sources: <folder>/stats.out from every version of each hosts file, and
#          <folder>/stats.png. The domains are counted the way rh
#          (https://github.com/StevenBlack/rhosts) counts them.

import argparse
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import matplotlib.dates as mdates
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.ticker import AutoMinorLocator, FuncFormatter, MaxNLocator
from PIL import Image

ROOT = Path(__file__).resolve().parent
SOURCE_PATHSPECS = ("alternates/*/hosts", "data/*/hosts", "extensions/*/hosts")
COUNT_RE = re.compile(r"[0-9]+")
OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

LINE_COLOR = "#3d99cc"
GRID_COLOR = "#b2b2b2"
FRAME_COLOR = "#999999"
CALLOUT_COLOR = "#e9f5ff"


class StatsError(Exception):
    pass


def git(*args, data=None):
    return subprocess.run(["git", *args], cwd=ROOT, input=data, stdout=subprocess.PIPE, check=True).stdout


class CatFile:
    """A git cat-file --batch process that reads one object at a time."""

    def __enter__(self):
        self.proc = subprocess.Popen(
            ["git", "cat-file", "--batch"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        return self

    def __exit__(self, exc_type, *_):
        self.proc.stdin.close()
        self.proc.stdout.close()
        if self.proc.wait() and exc_type is None:
            raise subprocess.CalledProcessError(self.proc.returncode, self.proc.args)

    def get(self, name):
        """Return (type, content), or (None, None) for a missing object."""

        self.proc.stdin.write(name.encode() + b"\n")
        self.proc.stdin.flush()
        header = self.proc.stdout.readline().split()
        if not header:
            raise StatsError("git cat-file quit early")
        if header[-1] in (b"missing", b"ambiguous"):
            return None, None
        _, objtype, size = header
        size = int(size)
        content = self.proc.stdout.read(size + 1)
        if len(content) != size + 1:
            raise StatsError(f"git cat-file cut {name} short")
        return objtype.decode(), content[:size]


def write_rows(path, rows):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(f"{day.isoformat()},{count}\n" for day, count in rows)


def read_rows(path):
    rows = []
    with open(path, encoding="utf-8") as f:
        for num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            day, _, count = line.partition(",")
            try:
                if not COUNT_RE.fullmatch(count):
                    raise ValueError
                rows.append((date.fromisoformat(day), int(count)))
            except ValueError:
                raise StatsError(f"{path}:{num}: bad row {line!r}") from None
    return rows


def collect_base():
    tags = git(
        "for-each-ref", "--sort=creatordate", "--format=%(refname) %(creatordate:short)", "refs/tags"
    ).decode().splitlines()

    rows = []
    with CatFile() as cat:
        for line in tags:
            ref, day = line.split(" ")
            objtype, content = cat.get(f"{ref}:readmeData.json")
            if objtype != "blob":
                continue
            base = json.loads(content).get("base")
            entries = base.get("entries") if base is not None else None
            if entries is None:
                continue
            if type(entries) is not int:
                raise StatsError(f"{ref}: base.entries is {entries!r}")
            rows.append((date.fromisoformat(day), entries))

    # Don't wipe stats.out on an empty run
    if not rows:
        raise StatsError("no stats found, are the tags fetched?")

    write_rows(ROOT / "stats.out", rows)
    return rows


def check_sources():
    # A shallow clone would silently cut the history short
    if git("rev-parse", "--is-shallow-repository").strip() == b"true":
        raise StatsError("shallow clone, run git fetch --unshallow first")


def source_folders():
    hosts = git("ls-files", "-z", "--", *SOURCE_PATHSPECS).split(b"\0")
    return [Path(os.fsdecode(path)).parent.as_posix() for path in hosts if path]


def count_domains(content):
    """
    Count the unique domains in a hosts file, like rh -q. The cache is keyed
    on the source of this function, so everything that changes the count
    belongs in here.
    """

    def is_domain(name):
        # rh only checks the dots and lengths, not the characters
        if "." not in name or ".." in name:
            return False
        name = name.removesuffix(".")
        return len(name.encode()) <= 253 and all(len(label.encode()) <= 63 for label in name.split("."))

    # Raises on a file that isn't UTF-8, like rh
    text = re.sub(r"#[^\n]*", "", content.decode())
    # Unicode White_Space, like Rust's split_whitespace. str.split() would
    # also split on \x1c-\x1f.
    names = set(re.split("[\t-\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+", text))
    # The names rh skips that would pass is_domain()
    names -= {"0.0.0.0", "127.0.0.1", "255.255.255.255", "localhost.localdomain"}
    return sum(1 for name in names if is_domain(name))


def load_cache(cache, count_id):
    """
    Read the "count blob" lines from the cache, so each version of a hosts
    file is only counted once. The first line identifies count_domains(), a
    change to it starts over. The count comes first so a cut-off line ends up
    with a short blob id, which is skipped.
    """

    cache.seek(0)
    text = cache.read()
    lines = text.split("\n")
    if lines[0] != count_id:
        cache.truncate(0)
        cache.write(count_id + "\n")
        cache.flush()
        return {}

    if not text.endswith("\n"):
        cache.write("\n")
    counts = {}
    for line in lines[1:]:
        fields = line.split()
        if len(fields) >= 2 and COUNT_RE.fullmatch(fields[0]) and OID_RE.fullmatch(fields[1]):
            counts[fields[1]] = int(fields[0])
    return counts


def source_rows(folder, counts, cache, cat):
    hosts = f"{folder}/hosts"

    # "tree date" for every commit that touched the hosts file
    commits = [line.split(" ") for line in git("log", "--reverse", "--format=%T %as", "--", hosts).decode().splitlines()]
    found = git(
        "cat-file", "--batch-check=%(objectname) %(objecttype)",
        data="".join(f"{tree}:{hosts}\n" for tree, _ in commits).encode(),
    ).decode().splitlines()

    versions = []
    for (_, day), line in zip(commits, found, strict=True):
        fields = line.split(" ")
        # Commits that deleted the file
        if fields[-1] == "missing":
            continue
        oid, objtype = fields
        if objtype != "blob":
            raise StatsError(f"{hosts} at {day} is a {objtype}")
        versions.append((oid, day))

    if not versions:
        raise StatsError(f"no commits for {hosts}")

    for oid, day in versions:
        if oid in counts:
            continue
        objtype, content = cat.get(oid)
        if objtype != "blob":
            raise StatsError(f"can't read {oid} for {hosts} at {day}")
        try:
            domains = count_domains(content)
        except UnicodeDecodeError as e:
            raise StatsError(f"{hosts} at {day}: {e}") from None
        cache.write(f"{domains} {oid}\n")
        cache.flush()
        counts[oid] = domains
        print(f"{folder} {day} {domains}", file=sys.stderr)

    return [(date.fromisoformat(day), counts[oid]) for oid, day in versions]


def collect_sources(updated):
    cache_path = ROOT / git("rev-parse", "--git-path", "sourcestats-cache").decode().rstrip("\n")
    count_id = "count " + hashlib.sha256(inspect.getsource(count_domains).encode()).hexdigest()

    with open(cache_path, "a+", encoding="utf-8", newline="") as cache, CatFile() as cat:
        counts = load_cache(cache, count_id)
        for folder in source_folders():
            rows = source_rows(folder, counts, cache, cat)
            write_rows(ROOT / folder / "stats.out", rows)
            plot_source(folder, rows, updated)


def plot(rows, path, header, base):
    days = [day for day, _ in rows]
    counts = [count for _, count in rows]

    fig = Figure(figsize=(8, 5.5), dpi=154)
    canvas = FigureCanvasAgg(fig)
    for (text, size, weight), y in zip(header, (0.944, 0.896, 0.858)):
        fig.text(0.5, y, text, ha="center", va="center", fontsize=size, fontweight=weight)

    ax = fig.add_axes((0.122, 0.124, 0.777, 0.711))
    ax.plot(days, counts, color=LINE_COLOR, linewidth=1.6, marker="o" if len(rows) == 1 else None, zorder=3)
    if base:
        ax.fill_between(days, counts, color=LINE_COLOR, alpha=0.2, linewidth=0, zorder=2)

    # 2% padding, like Mathematica's default
    first, last = mdates.date2num(min(days)), mdates.date2num(max(days))
    span = max(last - first, 30)
    ax.set_xlim(first - 0.02 * span, last + 0.02 * span)
    top = max(counts) * 1.08 or 1
    ax.set_ylim(0 if base else -0.02 * top, top)

    # Just outside the frame, where the right tick labels are
    callout = ax.annotate(
        str(counts[-1]),
        xy=(days[-1], counts[-1]),
        xytext=(1.012, counts[-1]),
        textcoords=("axes fraction", "data"),
        ha="left",
        va="center",
        fontsize=8.5,
        fontweight="bold" if base else "normal",
        bbox={"boxstyle": "square,pad=0.25", "facecolor": CALLOUT_COLOR, "edgecolor": FRAME_COLOR, "linewidth": 0.8},
        arrowprops={"arrowstyle": "-", "color": FRAME_COLOR, "linewidth": 0.8, "shrinkA": 0, "shrinkB": 0},
        zorder=4,
    )

    if base:
        # Quarters and years, every 10 000 and 50 000 domains
        lo, hi = ax.get_xlim()
        for year in range(mdates.num2date(lo).year, mdates.num2date(hi).year + 1):
            for month in (1, 4, 7, 10):
                x = mdates.date2num(date(year, month, 1))
                if lo <= x <= hi:
                    ax.axvline(x, color=GRID_COLOR, linestyle=":", linewidth=1.2 if month == 1 else 0.6, zorder=1)
        for y in range(10000, int(top) + 1, 10000):
            ax.axhline(y, color=GRID_COLOR, linestyle=":", linewidth=1.2 if y % 50000 == 0 else 0.6, zorder=1)
    else:
        ax.grid(which="major", color=GRID_COLOR, linestyle=":", linewidth=0.9)
        ax.set_axisbelow(True)

    locator = mdates.AutoDateLocator(minticks=3, maxticks=7)
    ax.xaxis.set_major_locator(locator)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    ax.xaxis.set_minor_locator(AutoMinorLocator())
    ax.yaxis.set_major_locator(MaxNLocator(nbins="auto", steps=[1, 2, 2.5, 5, 10], integer=True))
    ax.yaxis.set_minor_locator(AutoMinorLocator())
    ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.0f}".replace(",", "\u2009")))
    ax.tick_params(which="both", direction="in", top=True, right=True, labelright=True, color=FRAME_COLOR, labelsize=9.5)
    ax.tick_params(which="major", length=5)
    ax.tick_params(which="minor", length=2.5)
    for spine in ax.spines.values():
        spine.set_color(FRAME_COLOR)
    ax.set_xlabel("Year", fontsize=10.5)
    ax.set_ylabel("Unique domains", fontsize=10.5)

    # Hide the right tick labels under the callout, the box is only placed
    # during a draw
    canvas.draw()
    box = callout.get_bbox_patch().get_window_extent()
    for tick in ax.yaxis.get_major_ticks():
        if tick.label2.get_window_extent().overlaps(box):
            tick.label2.set_visible(False)
    canvas.draw()

    image = Image.frombuffer("RGBA", canvas.get_width_height(), canvas.buffer_rgba(), "raw", "RGBA", 0, 1)
    # A palette is plenty for a few flat colors and keeps the files small
    image = image.convert("RGB").quantize(256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
    image.save(path, optimize=True)


def plot_base(rows, updated):
    header = [
        ("Hosts file size history", 16, "bold"),
        ("base version: (adware + malware) only", 12, "bold"),
        (updated, 12, "normal"),
    ]
    plot(rows, ROOT / "hosts_file_size_history.png", header, base=True)


def plot_source(folder, rows, updated):
    rows = [(day, count) for day, count in rows if count > 0]
    if not rows:
        print(f"Warning: {folder} has no domains, skipping its graph", file=sys.stderr)
        return
    header = [
        (f"{Path(folder).name} domain tally history", 16, "bold"),
        (updated, 12, "normal"),
        (f"latest: {rows[-1][1]} domains", 12, "normal"),
    ]
    plot(rows, ROOT / folder / "stats.png", header, base=False)


def main():
    parser = argparse.ArgumentParser(description="Rebuild the stats.out files and their graphs.")
    parser.add_argument("which", nargs="?", choices=("all", "base", "sources"), default="all")
    parser.add_argument("--plot-only", action="store_true", help="redraw the graphs from the current stats.out files")
    args = parser.parse_args()

    updated = datetime.now(timezone.utc).strftime("updated: %a %d %b %Y %H:%M:%S UTC")
    do_base = args.which in ("all", "base")
    do_sources = args.which in ("all", "sources")

    try:
        # Check before the base stats so a shallow clone fails fast
        if do_sources and not args.plot_only:
            check_sources()

        if do_base:
            rows = read_rows(ROOT / "stats.out") if args.plot_only else collect_base()
            plot_base(rows, updated)

        if do_sources and args.plot_only:
            for folder in source_folders():
                path = ROOT / folder / "stats.out"
                if not path.is_file():
                    print(f"Warning: {folder} has no stats.out, skipping its graph", file=sys.stderr)
                    continue
                plot_source(folder, read_rows(path), updated)
        elif do_sources:
            collect_sources(updated)
    except (StatsError, subprocess.CalledProcessError, ValueError) as e:
        sys.exit(f"Error: {e}")


if __name__ == "__main__":
    main()
