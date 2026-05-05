#!/usr/bin/env python3

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

SIDECAR_PATH = Path("godot/bin/.2dog-build-config.json")

if sys.platform == "win32":
    os.system("chcp 65001 > NUL")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

import rich.markup
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

console = Console()
global_start_time = time.time()

class Platform(Enum):
    WINDOWS = "windows"
    LINUX = "linuxbsd"
    MACOS = "macos"


class Arch(Enum):
    X86_64 = "x86_64"
    ARM64 = "arm64"


@dataclass
class PlatformConfig:
    """Platform-specific build configuration."""

    godot_platform: str
    godot_arch: str
    godot_exe: str
    lib_path_var: str
    path_separator: str
    lib_extension: str
    lib_prefix: str


def detect_platform() -> Platform:
    """Auto-detect the current platform."""
    system = platform.system()
    if system == "Windows":
        return Platform.WINDOWS
    if system == "Linux":
        return Platform.LINUX
    if system == "Darwin":
        return Platform.MACOS

    console.print(f"[bold red]Unsupported platform: {system}[/bold red]")
    sys.exit(1)


def detect_arch() -> Arch:
    """Auto-detect the current architecture."""
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return Arch.X86_64
    if machine in ("arm64", "aarch64"):
        return Arch.ARM64

    console.print(f"[bold yellow]Unknown architecture '{machine}', defaulting to x86_64[/bold yellow]")
    return Arch.X86_64


def get_platform_config(platform_override: str | None = None, arch_override: str | None = None) -> PlatformConfig:
    """Get platform configuration, with optional overrides for CI/cross-compilation."""

    # Determine platform
    if platform_override and platform_override != "auto":
        try:
            plat = Platform(platform_override)
        except ValueError:
            console.print(f"[bold red]Invalid platform: {platform_override}[/bold red]")
            console.print(f"Valid options: {', '.join(p.value for p in Platform)}")
            sys.exit(1)
    else:
        plat = detect_platform()

    # Determine architecture
    if arch_override and arch_override != "auto":
        try:
            arch = Arch(arch_override)
        except ValueError:
            console.print(f"[bold red]Invalid architecture: {arch_override}[/bold red]")
            console.print(f"Valid options: {', '.join(a.value for a in Arch)}")
            sys.exit(1)
    else:
        arch = detect_arch()

    arch_str = arch.value

    if plat == Platform.WINDOWS:
        # Absolute path from repo root (works regardless of cwd)
        return PlatformConfig(
            godot_platform=Platform.WINDOWS.value,
            godot_arch=arch_str,
            godot_exe=os.path.abspath(f"godot/bin/godot.windows.editor.{arch_str}.executable.mono.exe"),
            lib_path_var="PATH",
            path_separator=";",
            lib_extension=".dll",
            lib_prefix="godot",
        )

    if plat == Platform.LINUX:
        # Relative to godot/ directory (we run with cwd="godot")
        return PlatformConfig(
            godot_platform=Platform.LINUX.value,
            godot_arch=arch_str,
            godot_exe=f"./bin/godot.linuxbsd.editor.{arch_str}.executable.mono",
            lib_path_var="LD_LIBRARY_PATH",
            path_separator=":",
            lib_extension=".so",
            lib_prefix="libgodot",
        )

    if plat == Platform.MACOS:
        # Relative to godot/ directory (we run with cwd="godot")
        return PlatformConfig(
            godot_platform=Platform.MACOS.value,
            godot_arch=arch_str,
            godot_exe=f"./bin/godot.macos.editor.{arch_str}.executable.mono",
            lib_path_var="DYLD_LIBRARY_PATH",
            path_separator=":",
            lib_extension=".dylib",
            lib_prefix="libgodot",
        )

    console.print(f"[bold red]Unsupported platform: {plat}[/bold red]")
    sys.exit(1)


def _read_sidecar() -> dict:
    if not SIDECAR_PATH.exists():
        return {}
    try:
        return json.loads(SIDECAR_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def _write_sidecar_key(key: str, value) -> None:
    data = _read_sidecar()
    data[key] = value
    SIDECAR_PATH.parent.mkdir(parents=True, exist_ok=True)
    SIDECAR_PATH.write_text(json.dumps(data, indent=2, sort_keys=True))


def _editor_flags(args, pc: "PlatformConfig") -> dict:
    return {
        "platform": pc.godot_platform,
        "arch": pc.godot_arch,
        "dev_build": args.dev_build,
        "scu_build": args.scu_build,
        "precision": args.precision,
    }


def _libgodot_flags(target: str, args, pc: "PlatformConfig") -> dict:
    use_dev_build = "no" if target == "template_release" else args.dev_build
    return {
        "platform": pc.godot_platform,
        "arch": pc.godot_arch,
        "target": target,
        "dev_build": use_dev_build,
        "scu_build": args.scu_build,
        "precision": args.precision,
        "debug_symbols": args.debug_symbols,
    }


def _glue_flags(args) -> dict:
    return {"precision": args.precision}


def _editor_artifact_exists(pc: "PlatformConfig") -> bool:
    ext = ".exe" if pc.godot_platform == "windows" else ""
    pattern = f"godot.{pc.godot_platform}.editor*.{pc.godot_arch}*.executable.mono{ext}"
    return any(Path("godot/bin").glob(pattern))


def _libgodot_artifact_exists(target: str, pc: "PlatformConfig") -> bool:
    pattern = (
        f"{pc.lib_prefix}.{pc.godot_platform}.{target}*.{pc.godot_arch}*"
        f".shared_library.mono{pc.lib_extension}"
    )
    return any(Path("godot/bin").glob(pattern))


def _glue_artifacts_exist() -> bool:
    tools_nupkgs = list(Path("godot/bin/GodotSharp/Tools/nupkgs").glob("*.nupkg"))
    feed_nupkgs = list(Path("godot/bin/packages").glob("*.nupkg"))
    return bool(tools_nupkgs) and bool(feed_nupkgs)


def _should_skip(sidecar_key: str, expected_flags: dict, artifacts_ok: bool) -> bool:
    stored = _read_sidecar().get(sidecar_key)
    return stored == expected_flags and artifacts_ok


def _remove_path(path: Path) -> bool:
    """Remove a file or directory (handles symlinks). Returns True if anything was removed."""
    if path.is_symlink() or path.is_file():
        path.unlink()
        return True
    if path.is_dir():
        shutil.rmtree(path)
        return True
    return False


def _remove_matching(directory: Path, pattern: str) -> list[Path]:
    """Remove all glob-matching entries under directory (non-recursive). Returns paths removed."""
    if not directory.exists():
        return []
    removed: list[Path] = []
    for path in directory.glob(pattern):
        if _remove_path(path):
            removed.append(path)
    return removed


def _drop_sidecar_key(key: str) -> None:
    data = _read_sidecar()
    if key in data:
        del data[key]
        if data:
            SIDECAR_PATH.write_text(json.dumps(data, indent=2, sort_keys=True))
        else:
            SIDECAR_PATH.unlink(missing_ok=True)


def _clean_editor(pc: "PlatformConfig") -> None:
    """Remove the editor binary(ies) we'd otherwise build."""
    ext = ".exe" if pc.godot_platform == "windows" else ""
    pattern = f"godot.{pc.godot_platform}.editor*.{pc.godot_arch}*.executable.mono{ext}"
    removed = _remove_matching(Path("godot/bin"), pattern)
    # Also remove debug-symbol bundles produced alongside (.dSYM on macOS, etc.)
    removed += _remove_matching(Path("godot/bin"), pattern + ".dSYM")
    removed += _remove_matching(Path("godot/bin"), pattern + ".debug")
    _drop_sidecar_key("editor")
    if removed:
        console.print(f"[dim]  cleaned {len(removed)} editor artifact(s)[/dim]")


def _clean_libgodot(target: str, pc: "PlatformConfig") -> None:
    """Remove the libgodot shared library for a single target."""
    pattern = (
        f"{pc.lib_prefix}.{pc.godot_platform}.{target}*.{pc.godot_arch}*"
        f".shared_library.mono{pc.lib_extension}"
    )
    removed = _remove_matching(Path("godot/bin"), pattern)
    removed += _remove_matching(Path("godot/bin"), pattern + ".dSYM")
    removed += _remove_matching(Path("godot/bin"), pattern + ".debug")
    # Remove this target's entry from the libgodot sidecar dict
    data = _read_sidecar()
    libgodot = data.get("libgodot")
    if isinstance(libgodot, dict) and target in libgodot:
        del libgodot[target]
        if not libgodot:
            del data["libgodot"]
        if data:
            SIDECAR_PATH.write_text(json.dumps(data, indent=2, sort_keys=True))
        else:
            SIDECAR_PATH.unlink(missing_ok=True)
    if removed:
        console.print(f"[dim]  cleaned {len(removed)} libgodot ({target}) artifact(s)[/dim]")


def _clean_glue() -> None:
    """Remove generated mono glue, GodotSharp assemblies, and the local NuGet feeds.

    Note: we do NOT remove godot/modules/mono/glue/*.gen.* files, because the glue
    step regenerates them anyway and they're tracked under the godot submodule.
    """
    targets = [
        Path("godot/bin/GodotSharp"),
        Path("godot/bin/packages"),
    ]
    n_removed = 0
    for path in targets:
        if _remove_path(path):
            n_removed += 1
    _drop_sidecar_key("glue")
    if n_removed:
        console.print(f"[dim]  cleaned {n_removed} glue/assembly directory(ies)[/dim]")


def _log_skip(step: str) -> None:
    total_elapsed = time.time() - global_start_time
    mins, secs = divmod(int(total_elapsed), 60)
    console.print(
        f"[bold green]✓[/bold green] Using existing {step} "
        f"[dim cyan]({mins:02d}:{secs:02d})[/dim cyan]"
    )


def _log_would_build(step: str) -> None:
    console.print(f"[bold yellow]![/bold yellow] Would rebuild: {step}")


def parse_arguments():
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="2dog libgodot + GodotSharp Build System",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    # Build configuration
    parser.add_argument(
        "--dev-build",
        type=str,
        choices=["yes", "no"],
        default="no",
        help="Enable development build features",
    )
    parser.add_argument(
        "--debug-symbols",
        type=str,
        choices=["yes", "no"],
        default="no",
        help="Include debug symbols in build",
    )
    parser.add_argument(
        "--scu-build",
        type=str,
        choices=["yes", "no"],
        default="yes",
        help="Enable Single Compilation Unit build",
    )
    parser.add_argument(
        "--precision",
        type=str,
        choices=["single", "double"],
        default="single",
        help="Floating-point precision for real_t (must match across native lib and C# assemblies)",
    )

    # Build steps control
    parser.add_argument(
        "--no-library",
        action="store_true",
        help="Skip building libgodot library",
    )

    parser.add_argument(
        "--no-editor",
        action="store_true",
        help="Skip compiling the Editor",
    )

    parser.add_argument(
        "--no-glue",
        action="store_true",
        help="Skip generating Mono glue",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebuild all steps even if artifacts exist with matching flags",
    )

    parser.add_argument(
        "--clean",
        action="store_true",
        help=(
            "Remove built artifacts before each step (respects --no-* flags). "
            "Editor binary, libgodot shared libraries, GodotSharp/, packages/, "
            "and matching sidecar entries are deleted; intermediate scons "
            "objects in godot/bin/obj/ are left intact."
        ),
    )

    parser.add_argument(
        "--verify",
        action="store_true",
        help="Only check artifacts against sidecar, don't build. Exit non-zero if any step would rebuild.",
    )

    # Platform/architecture overrides for CI
    parser.add_argument(
        "--platform",
        type=str,
        choices=["auto", "windows", "linuxbsd", "macos"],
        default="auto",
        help="Override target platform (for CI/cross-compilation)",
    )
    parser.add_argument(
        "--arch",
        type=str,
        choices=["auto", "x86_64", "arm64"],
        default="auto",
        help="Override target architecture (for CI/cross-compilation)",
    )
    parser.add_argument(
        "--target",
        type=str,
        choices=["all", "template_release", "template_debug", "editor"],
        default="all",
        help="Build specific libgodot target only (for CI)",
    )
    parser.add_argument(
        "--cache-path",
        type=str,
        default="",
        help="SCons cache directory path (passed as cache_path= to scons)",
    )

    return parser.parse_args()


def run_with_live_output(cmd, cwd=None, description="Running command..."):
    """Run a subprocess with live output streaming and elapsed time."""
    start_time = time.time()
    all_output: list[str] = []  # Capture all output for error reporting

    # Create a display for the running command
    with Live(console=console, refresh_per_second=4) as live:
        process = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            universal_newlines=True,
        )

        # Stream output
        for line in iter(process.stdout.readline, ""):
            if line:
                line_stripped = line.rstrip()
                all_output.append(line_stripped)

                if line_stripped:
                    last_line = line_stripped
                    elapsed = time.time() - start_time
                    mins, secs = divmod(int(elapsed), 60)

                    # Update display
                    display = Text()
                    display.append("+ ", style="bold cyan")
                    display.append(f"{description}", style="bold cyan")
                    display.append(f" [{mins:02d}:{secs:02d}]", style="dim cyan")
                    display.append("\n  ")
                    display.append(last_line[:120], style="dim")  # Limit line length

                    live.update(display)

        process.wait()

        # Final display update
        display = Text()
        display.append("  ", style="bold cyan")
        display.append(f"{description}", style="bold cyan")
        display.append(f" [{mins:02d}:{secs:02d}]", style="dim cyan")
        display.append("\n  ")
        display.append(last_line[:120], style="dim")  # Limit line length

        live.update(display)
        live.stop()

        elapsed = time.time() - start_time
        mins, secs = divmod(int(elapsed), 60)

        if process.returncode != 0:
            console.print(
                f"[bold red]✗ Failed:[/bold red] {description} "
                f"[dim cyan]({mins:02d}:{secs:02d})[/dim cyan]"
            )
            console.print()
            console.print(
                Panel(
                    rich.markup.escape("\n".join(all_output[-50:])),  # Show last 50 lines
                    title="[bold red]Error Output (last 50 lines)[/bold red]",
                    border_style="red",
                )
            )
            sys.exit(process.returncode)

        total_elapsed = time.time() - global_start_time
        mins, secs = divmod(int(total_elapsed), 60)
        console.print(
            f"[bold green]✓[/bold green] {description} "
            f"[dim cyan]({mins:02d}:{secs:02d})[/dim cyan]"
        )


def show_build_config(args, platform_config: PlatformConfig):
    """Display build configuration in a nice table."""
    table = Table(title="Build Configuration", show_header=True, header_style="bold magenta")
    table.add_column("Setting", style="cyan")
    table.add_column("Value", style="green")

    table.add_row("Platform", platform_config.godot_platform)
    table.add_row("Architecture", platform_config.godot_arch)
    table.add_row("Debug Symbols (separate)", args.debug_symbols)
    table.add_row("SCU Build", args.scu_build)
    table.add_row("Dev Build", args.dev_build)
    table.add_row("Precision", args.precision)

    # Build steps
    table.add_row("─" * 30, "─" * 11)
    table.add_row("Skip Editor Build", "Yes" if args.no_editor else "No")
    table.add_row("Skip Glue Generation", "Yes" if args.no_glue else "No")
    table.add_row("Skip Library Build", "Yes" if args.no_library else "No")
    table.add_row("Force Rebuild", "Yes" if args.force else "No")
    table.add_row("Clean Before Build", "Yes" if args.clean else "No")
    table.add_row("Verify Only", "Yes" if args.verify else "No")

    console.print(table)
    console.print()


def build_editor(args, platform_config: PlatformConfig) -> bool:
    """Build Godot executable. Returns True if build ran, False if skipped."""
    flags = _editor_flags(args, platform_config)
    if args.clean and not args.verify:
        _clean_editor(platform_config)
    if not args.force and _should_skip(
        "editor", flags, _editor_artifact_exists(platform_config)
    ):
        _log_skip("editor")
        return False
    if args.verify:
        _log_would_build("editor")
        return True

    console.print("\n[bold yellow]┌── Building Godot Editor ──┐[/bold yellow]")
    task_desc = "Building Godot Editor (with mono)"
    cmd = [
        "scons",
        f"platform={platform_config.godot_platform}",
        f"arch={platform_config.godot_arch}",
        "target=editor",
        "module_mono_enabled=yes",
        "extra_suffix=executable",
        "d3d12=no",
        f"dev_build={args.dev_build}",
        f"scu_build={args.scu_build}",
        f"precision={args.precision}",
        "debug_symbols=true",
        "separate_debug_symbols=true",
    ]
    if args.cache_path:
        cmd.append(f"cache_path={args.cache_path}")
    run_with_live_output(cmd, cwd="godot", description=task_desc)
    _write_sidecar_key("editor", flags)
    return True


def build_libgodot(args, platform_config: PlatformConfig) -> bool:
    """Build the libgodot library. Returns True if any target was built."""
    # Determine which targets to build
    if args.target == "all":
        targets = ["template_release", "template_debug", "editor"]
    else:
        targets = [args.target]

    sidecar = _read_sidecar()
    stored_libgodot = sidecar.get("libgodot", {}) if isinstance(sidecar.get("libgodot"), dict) else {}
    any_built = False
    header_printed = False

    for target in targets:
        flags = _libgodot_flags(target, args, platform_config)
        if args.clean and not args.verify:
            _clean_libgodot(target, platform_config)
            # Sidecar may have been rewritten by the clean; refresh.
            stored_libgodot = _read_sidecar().get("libgodot", {}) or {}
            if not isinstance(stored_libgodot, dict):
                stored_libgodot = {}
        artifacts_ok = _libgodot_artifact_exists(target, platform_config)
        skip = not args.force and stored_libgodot.get(target) == flags and artifacts_ok
        if skip:
            _log_skip(f"libgodot ({target})")
            continue
        if args.verify:
            _log_would_build(f"libgodot ({target})")
            any_built = True
            continue

        if not header_printed:
            console.print("\n[bold yellow]┌── Building libgodot ──┐[/bold yellow]")
            header_printed = True

        use_dev_build = flags["dev_build"]
        task_desc = (
            "Building libgodot ("  # noqa: W503
            f"target={target}, platform={platform_config.godot_platform}, "
            f"arch={platform_config.godot_arch}, dev_build={use_dev_build})"
        )

        cmd = [
            "scons",
            f"platform={platform_config.godot_platform}",
            f"arch={platform_config.godot_arch}",
            f"target={target}",
            "module_mono_enabled=yes",
            "d3d12=no",
            "library_type=shared_library",
            "extra_suffix=shared_library",
            f"dev_build={use_dev_build}",
            f"scu_build={args.scu_build}",
            f"precision={args.precision}",
            f"debug_symbols={args.debug_symbols}",
            f"separate_debug_symbols={args.debug_symbols}",
            # Allow --path override at runtime (needed for libgodot to load projects)
            "disable_path_overrides=no",
        ]
        if args.cache_path:
            cmd.append(f"cache_path={args.cache_path}")
        run_with_live_output(cmd, cwd="godot", description=task_desc)

        stored_libgodot[target] = flags
        _write_sidecar_key("libgodot", stored_libgodot)
        any_built = True

    return any_built


def generate_glue(args, platform_config: PlatformConfig) -> bool:
    """Generate Mono glue files. Returns True if generation ran."""
    flags = _glue_flags(args)
    if args.clean and not args.verify:
        _clean_glue()
    if not args.force and _should_skip("glue", flags, _glue_artifacts_exist()):
        _log_skip("glue + assemblies")
        return False
    if args.verify:
        _log_would_build("glue + assemblies")
        return True

    console.print("\n[bold yellow]┌── Generating Mono Glue ──┐[/bold yellow]")

    task_desc = "Creating NuGet packages directory"
    os.makedirs("godot/bin/GodotSharp/Tools/nupkgs", exist_ok=True)

    task_desc = "Clear NuGet locals"
    run_with_live_output(
        ["dotnet", "nuget", "locals", "all", "--clear"],
        description=task_desc,
    )

    task_desc = "Generating Mono glue files"
    run_with_live_output(
        [
            platform_config.godot_exe,
            "--headless",
            "--generate-mono-glue",
            "./modules/mono/glue",
        ],
        cwd="godot",
        description=task_desc,
    )

    task_desc = "Building C# assemblies and NuGet packages"
    run_with_live_output(
        [
            "python",
            "./modules/mono/build_scripts/build_assemblies.py",
            "--godot-platform",
            platform_config.godot_platform,
            "--godot-output-dir",
            "./bin",
            "--push-nupkgs-local",
            "./bin/packages",
            "--precision",
            args.precision,
        ],
        cwd="godot",
        description=task_desc,
    )

    _write_sidecar_key("glue", flags)
    return True


def main():
    args = parse_arguments()
    # Resolve cache path to absolute so it works regardless of scons cwd
    if args.cache_path:
        args.cache_path = os.path.abspath(args.cache_path)
    platform_config = get_platform_config(
        platform_override=args.platform,
        arch_override=args.arch,
    )

    show_build_config(args, platform_config)

    console.print(
        Panel.fit(
            f" [bold white]2dog[/bold white] [bold cyan]libgodot and GodotSharp Build System[/bold cyan]\n"
            "[dim]Building custom Godot engine with C# support[/dim]\n"
            "[dim]ETA about [underline] 30 min [/underline] per platform the 1st time[/dim]",
            border_style="cyan",
        )
    )

    any_would_build = False
    if not args.no_editor:
        any_would_build |= build_editor(args, platform_config)

    if not args.no_glue:
        any_would_build |= generate_glue(args, platform_config)

    if not args.no_library:
        any_would_build |= build_libgodot(args, platform_config)

    if args.verify:
        if any_would_build:
            console.print("\n[bold red]✗ Verify failed:[/bold red] one or more steps would rebuild.")
            sys.exit(1)
        console.print("\n[bold green]✓ Verify passed:[/bold green] all artifacts match recorded flags.")
        sys.exit(0)

    # Final success message
    console.print()

    total_elapsed = time.time() - global_start_time
    mins, secs = divmod(int(total_elapsed), 60)
    console.print(
        f""
    )

    console.print(
        Panel.fit(
            f"[bold green]✓ Build Complete after {mins:02d}min, {secs:02d}sec\n\n"
            "Run the project using:\n"
            "[cyan]  dotnet build platforms[/cyan]\n"
            "[cyan]  cd demo[/cyan]\n"
            "[cyan]  dotnet run[/cyan]",
            border_style="green",
        )
    )


if __name__ == "__main__":
    # noinspection PyBroadException
    try:
        main()
    except KeyboardInterrupt:
        console.print("\n[bold red]Build cancelled by user[/bold red]")
        sys.exit(1)
    except Exception as e:  # noqa: F841
        console.print("\n[bold red]Build failed with error:[/bold red]")
        import traceback

        console.print(traceback.format_exc(), markup=False)
        sys.exit(1)
