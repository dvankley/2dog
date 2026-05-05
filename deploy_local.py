#!/usr/bin/env python3
"""Pack 2dog projects in dependency order and push to a local NuGet source.

Two problems make naive `dotnet pack 2dog.sln && dotnet nuget push` unreliable
for iterative local development:

1. **Pack ordering.** Consumer projects (demo, twodog.tests) PackageReference
   the 2dog library at $(TwoDogVersion). When that version is bumped, solution-
   wide pack fails restore for those projects. We pack the packable projects
   only, in dependency order: natives → 2dog → consumers of 2dog.

2. **Same-version overwrites.** When iterating without bumping the version,
   `dotnet nuget push` against a local feed refuses to overwrite an existing
   (id, version), and NuGet's global package cache is treated as canonical for
   that version even after the feed is updated. We resolve the feed and cache
   to filesystem paths, delete matching files from the feed, push, then clear
   the matching global package cache entries.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

console = Console()
REPO_ROOT = Path(__file__).parent
PACKAGES_DIR = REPO_ROOT / "packages"
DEFAULT_GLOBAL_PACKAGES_DIR = Path.home() / ".nuget" / "packages"

# Order matters: natives have no inter-project deps, then the library,
# then packages that PackageReference the library at $(TwoDogVersion).
PACK_ORDER: list[tuple[str, Path]] = [
    ("Native platform packages", REPO_ROOT / "platforms" / "platforms.slnf"),
    ("2dog library",             REPO_ROOT / "twodog" / "twodog.csproj"),
    ("2dog.xunit",               REPO_ROOT / "twodog.xunit" / "twodog.xunit.csproj"),
    ("2dog templates",           REPO_ROOT / "templates" / "2dog.Templates.csproj"),
]

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Pack 2dog projects in dependency order and push to a local NuGet source.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument(
        "--source",
        default=os.environ.get("LOCAL_NUGET_SOURCE"),
        help=(
            "Local NuGet source: a filesystem path, or a source name registered "
            "via `dotnet nuget add source`. Defaults to $LOCAL_NUGET_SOURCE."
        ),
    )
    p.add_argument(
        "-c", "--configuration",
        default="Release",
        help="Build configuration",
    )
    p.add_argument(
        "--no-pack",
        action="store_true",
        help="Skip pack step; push whatever .nupkg files are already in packages/",
    )
    p.add_argument(
        "--no-push",
        action="store_true",
        help="Skip push step; only pack projects",
    )
    p.add_argument(
        "--no-clear-cache",
        action="store_true",
        help=(
            "Don't clear the resolved NuGet global packages folder for each "
            "pushed package. Without clearing, consumers may continue to see "
            "the previous content for an unchanged version."
        ),
    )
    p.add_argument(
        "--keep-existing",
        action="store_true",
        help=(
            "Don't pre-delete same-version files from the local feed. Push "
            "will fail if (id, version) already exists. Equivalent to the "
            "old --skip-duplicate behavior, except it surfaces collisions."
        ),
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Show what would be packed, deleted, pushed, and cache-cleared "
            "without changing files or invoking dotnet pack/push."
        ),
    )
    return p.parse_args()


# ---------------------------------------------------------------- pack stage

def pack_project(label: str, path: Path, configuration: str) -> bool:
    rel = path.relative_to(REPO_ROOT)
    console.print(f"\n[bold cyan]▶ Packing:[/bold cyan] {label} [dim]({rel})[/dim]")
    result = subprocess.run(
        ["dotnet", "pack", str(path), "-c", configuration],
        cwd=REPO_ROOT,
    )
    if result.returncode != 0:
        console.print(f"  [bold red]✗ Pack failed:[/bold red] {label}")
        return False
    console.print(f"  [bold green]✓ Packed:[/bold green] {label}")
    return True


def clean_package_output(dry_run: bool) -> None:
    """Remove generated NuGet package artifacts before packing fresh ones."""
    if not PACKAGES_DIR.exists():
        if dry_run:
            console.print(f"  [dim]dry-run: would create {PACKAGES_DIR}[/dim]")
        else:
            PACKAGES_DIR.mkdir(parents=True)
        return

    artifacts = (
        sorted(PACKAGES_DIR.glob("*.nupkg"))
        + sorted(PACKAGES_DIR.glob("*.snupkg"))
    )
    if not artifacts:
        return

    plural = "s" if len(artifacts) != 1 else ""
    if dry_run:
        console.print(
            f"  [dim]dry-run: would remove {len(artifacts)} existing package "
            f"artifact{plural} from packages/[/dim]"
        )
        return

    for artifact in artifacts:
        artifact.unlink()
    console.print(
        f"  [dim]removed {len(artifacts)} existing package "
        f"artifact{plural} from packages/[/dim]"
    )


def find_packages() -> list[Path]:
    if not PACKAGES_DIR.exists():
        console.print(f"[bold red]Packages directory not found:[/bold red] {PACKAGES_DIR}")
        sys.exit(1)

    # Symbol packages (.snupkg) ride along with their main .nupkg automatically
    # on most feeds; exclude from the explicit push list.
    packages = sorted(PACKAGES_DIR.glob("*.nupkg"))
    packages = [p for p in packages if not p.name.endswith(".snupkg")]
    return packages


# ---------------------------------------------------------------- source resolution

def resolve_source_to_path(source: str) -> Path | None:
    """If `source` is (or names) a filesystem path, return it; else None."""
    candidate = Path(source).expanduser()
    if candidate.is_dir():
        return candidate.resolve()
    # Try resolving as a registered NuGet source name.
    try:
        result = subprocess.run(
            ["dotnet", "nuget", "list", "source"],
            cwd=REPO_ROOT,
            capture_output=True, text=True, check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    # Parse the `dotnet nuget list source` output. Format:
    #   1.  <name> [Enabled]
    #       <url-or-path>
    name_line_re = re.compile(r"^\s*\d+\.\s+(?P<name>.+?)\s+\[(Enabled|Disabled)\]\s*$")
    lines = result.stdout.splitlines()
    for i, line in enumerate(lines):
        m = name_line_re.match(line)
        if m and m.group("name") == source and i + 1 < len(lines):
            url_or_path = lines[i + 1].strip()
            if url_or_path and not url_or_path.startswith(("http://", "https://")):
                p = Path(url_or_path).expanduser()
                if p.is_dir():
                    return p.resolve()
            return None
    return None


def resolve_global_packages_dir() -> Path:
    """Return the NuGet global packages folder, honoring repo NuGet config."""
    try:
        result = subprocess.run(
            ["dotnet", "nuget", "locals", "global-packages", "--list"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        console.print(
            f"[yellow]Note:[/yellow] could not resolve NuGet global packages "
            f"folder; falling back to [cyan]{DEFAULT_GLOBAL_PACKAGES_DIR}[/cyan]."
        )
        return DEFAULT_GLOBAL_PACKAGES_DIR

    for line in result.stdout.splitlines():
        if line.lower().startswith("global-packages:"):
            raw_path = line.split(":", 1)[1].strip()
            if raw_path:
                path = Path(raw_path).expanduser()
                if not path.is_absolute():
                    path = REPO_ROOT / path
                return path.resolve()

    console.print(
        f"[yellow]Note:[/yellow] could not parse NuGet global packages folder; "
        f"falling back to [cyan]{DEFAULT_GLOBAL_PACKAGES_DIR}[/cyan]."
    )
    return DEFAULT_GLOBAL_PACKAGES_DIR


# ---------------------------------------------------------------- push stage

def _child_text(parent: ET.Element, child_name: str) -> str | None:
    for child in parent:
        local_name = child.tag.rsplit("}", 1)[-1]
        if local_name == child_name and child.text:
            return child.text.strip()
    return None


def parse_nupkg(path: Path) -> tuple[str, str] | None:
    """Extract (id, version) from the package's embedded .nuspec metadata."""
    try:
        with zipfile.ZipFile(path) as package:
            nuspec_names = [
                name for name in package.namelist()
                if name.lower().endswith(".nuspec")
            ]
            if not nuspec_names:
                return None
            with package.open(nuspec_names[0]) as nuspec:
                root = ET.parse(nuspec).getroot()
    except (zipfile.BadZipFile, KeyError, ET.ParseError):
        return None

    metadata = None
    for child in root:
        if child.tag.rsplit("}", 1)[-1] == "metadata":
            metadata = child
            break
    if metadata is None:
        return None

    pkg_id = _child_text(metadata, "id")
    version = _child_text(metadata, "version")
    if not pkg_id or not version:
        return None
    return pkg_id, version


def existing_feed_entries(feed: Path, pkg_id: str, version: str) -> list[Path]:
    """Find same-(id, version) entries in hierarchical and flat feeds."""
    entries: list[Path] = []
    seen: set[Path] = set()

    def add_if_exists(path: Path) -> None:
        if not path.exists():
            return
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        entries.append(path)

    # Hierarchical: <feed>/<id>/<version>/
    add_if_exists(feed / pkg_id.lower() / version.lower())
    # Some tools use case-preserved directories
    add_if_exists(feed / pkg_id / version)
    # Flat: <feed>/<id>.<version>.nupkg (and .snupkg)
    for ext in (".nupkg", ".snupkg"):
        add_if_exists(feed / f"{pkg_id}.{version}{ext}")
        add_if_exists(feed / f"{pkg_id.lower()}.{version.lower()}{ext}")
    return entries


def remove_existing_from_feed(feed: Path, pkg_id: str, version: str, dry_run: bool) -> int:
    """Remove same-(id, version) entries from a filesystem feed."""
    entries = existing_feed_entries(feed, pkg_id, version)
    if dry_run:
        return len(entries)

    for entry in entries:
        if entry.is_dir():
            shutil.rmtree(entry)
        elif entry.is_file():
            entry.unlink()
    return len(entries)


def clear_global_cache_entry(
    global_packages_dir: Path,
    pkg_id: str,
    version: str,
    dry_run: bool,
) -> bool:
    """Remove <global-packages>/<id>/<version>/ if present."""
    path = global_packages_dir / pkg_id.lower() / version.lower()
    if path.is_dir():
        if not dry_run:
            shutil.rmtree(path)
        return True
    return False


def push_package(package: Path, source: str) -> bool:
    """`dotnet nuget push` without --skip-duplicate; collisions surface as errors."""
    result = subprocess.run(
        ["dotnet", "nuget", "push", str(package), "--source", source],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        console.print(f"  [bold red]✗[/bold red] {package.name}")
        err = (result.stderr.strip() or result.stdout.strip()).splitlines()
        for line in err[:5]:
            console.print(f"    [dim red]{line}[/dim red]")
        return False

    console.print(f"  [bold green]✓[/bold green] {package.name}")
    return True


# ---------------------------------------------------------------- orchestration

def main() -> None:
    args = parse_args()

    if not args.no_push and not args.source:
        console.print("[bold red]No local NuGet source specified.[/bold red]")
        console.print(
            "Pass [cyan]--source /path/to/local/feed[/cyan] "
            "or set [cyan]LOCAL_NUGET_SOURCE[/cyan]."
        )
        sys.exit(1)

    # ----- Pack stage
    if not args.no_pack:
        console.print(
            Panel.fit(
                f"[bold white]{'Would pack' if args.dry_run else 'Packing'} "
                "2dog projects[/bold white] "
                f"[dim](configuration: {args.configuration})[/dim]",
                border_style="cyan",
            )
        )
        for label, path in PACK_ORDER:
            if not path.exists():
                console.print(f"[bold red]Missing project:[/bold red] {path}")
                sys.exit(1)

        clean_package_output(args.dry_run)

        for label, path in PACK_ORDER:
            if args.dry_run:
                rel = path.relative_to(REPO_ROOT)
                console.print(f"  [dim]dry-run: would pack {label} ({rel})[/dim]")
                continue
            if not pack_project(label, path, args.configuration):
                sys.exit(1)

    # ----- Push stage
    if args.no_push:
        console.print("\n[bold yellow]⊘ Skipping push (--no-push)[/bold yellow]")
        return

    packages = find_packages()
    if not packages:
        console.print("[bold red]No .nupkg files found in packages/[/bold red]")
        console.print("Run without --no-pack, or run [cyan]dotnet pack[/cyan] first.")
        sys.exit(1)

    # Resolve source to a filesystem path so we can pre-delete and check that
    # the path looks sane. If we can't resolve it (e.g. it's an HTTP feed or
    # an unknown name), pre-delete is skipped and we just push.
    feed_path = resolve_source_to_path(args.source)
    if feed_path is None and not args.keep_existing:
        console.print(
            f"[yellow]Note:[/yellow] could not resolve "
            f"[cyan]{args.source}[/cyan] to a filesystem path; same-version "
            "overwrites may fail. Use --keep-existing to suppress this note."
        )

    # Pre-compute (id, version) for all packages; abort if any can't be parsed
    # so we don't silently skip a clean-up the user expects to happen.
    parsed: list[tuple[Path, str, str]] = []
    for pkg in packages:
        info = parse_nupkg(pkg)
        if info is None:
            console.print(f"[bold red]Cannot parse package metadata:[/bold red] {pkg.name}")
            sys.exit(1)
        parsed.append((pkg, info[0], info[1]))

    # Show what we're about to push
    table = Table(title="Packages to Push", show_header=True, header_style="bold magenta")
    table.add_column("Package ID", style="cyan")
    table.add_column("Version", style="magenta")
    table.add_column("Size", style="green", justify="right")

    for pkg, pkg_id, version in parsed:
        size_kb = pkg.stat().st_size / 1024
        if size_kb >= 1024:
            size_str = f"{size_kb / 1024:.1f} MB"
        else:
            size_str = f"{size_kb:.0f} KB"
        table.add_row(pkg_id, version, size_str)

    console.print()
    console.print(table)
    console.print()

    console.print(
        Panel.fit(
            f"[bold white]{'Would push' if args.dry_run else 'Pushing'} "
            f"{len(parsed)} package(s) to[/bold white] "
            f"[cyan]{args.source}[/cyan]"
            + (f" [dim]({feed_path})[/dim]" if feed_path else ""),
            border_style="cyan",
        )
    )

    failed: list[Path] = []
    feed_removed_total = 0
    cache_cleared_total = 0
    global_packages_dir = None if args.no_clear_cache else resolve_global_packages_dir()
    feed_is_package_output = feed_path == PACKAGES_DIR.resolve() if feed_path else False

    for pkg, pkg_id, version in parsed:
        # 1. Wipe same-version from the local feed so push doesn't refuse.
        if feed_path is not None and not args.keep_existing and not feed_is_package_output:
            n = remove_existing_from_feed(feed_path, pkg_id, version, args.dry_run)
            feed_removed_total += n
            if n:
                console.print(
                    f"  [dim]↻ {'would remove' if args.dry_run else 'removed'} "
                    f"existing {pkg_id} {version} "
                    f"from feed ({n} entr{'y' if n == 1 else 'ies'})[/dim]"
                )

        # 2. Push.
        if feed_is_package_output:
            console.print(
                f"  [dim]⊘ {pkg.name} already in local feed output directory[/dim]"
            )
        elif args.dry_run:
            console.print(f"  [dim]dry-run: would push {pkg.name}[/dim]")
        elif not push_package(pkg, args.source):
            failed.append(pkg)
            continue

        # 3. Wipe the global cache entry so the next restore picks up the
        #    fresh (id, version) content rather than the old extracted copy.
        if global_packages_dir is not None:
            if clear_global_cache_entry(global_packages_dir, pkg_id, version, args.dry_run):
                cache_cleared_total += 1
                console.print(
                    f"  [dim]↻ {'would clear' if args.dry_run else 'cleared'} "
                    f"{global_packages_dir / pkg_id.lower() / version.lower()}[/dim]"
                )

    console.print()

    if failed:
        console.print(
            Panel.fit(
                f"[bold red]✗ {len(failed)} package(s) failed to push[/bold red]",
                border_style="red",
            )
        )
        sys.exit(1)

    if args.dry_run:
        summary = (
            f"[bold green]✓ Dry run complete for {len(parsed)} package(s) "
            f"targeting {args.source}[/bold green]"
        )
    else:
        summary = (
            f"[bold green]✓ All {len(parsed)} package(s) deployed to "
            f"{args.source}[/bold green]"
        )
    if feed_removed_total or cache_cleared_total:
        removed_verb = "Would remove" if args.dry_run else "Removed"
        cleared_verb = "would clear" if args.dry_run else "cleared"
        summary += (
            f"\n[dim]{removed_verb} {feed_removed_total} stale feed entr"
            f"{'y' if feed_removed_total == 1 else 'ies'}, "
            f"{cleared_verb} {cache_cleared_total} global cache entr"
            f"{'y' if cache_cleared_total == 1 else 'ies'}.[/dim]"
        )
    console.print(Panel.fit(summary, border_style="green"))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[bold red]Cancelled by user[/bold red]")
        sys.exit(1)
