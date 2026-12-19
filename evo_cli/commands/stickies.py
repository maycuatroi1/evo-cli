import json
import sys
from pathlib import Path

import rich_click as click
from rich.table import Table
from rich.text import Text

from evo_cli.console import console, error, info, success, warning
from evo_cli.stickies import (
    CORNERS,
    DEFAULT_WIDTH,
    STICKY_COLORS,
    StickiesError,
    StickyTask,
    clear_stickies,
    list_stickies,
    remove_stickies,
    show_stickies,
    tile_stickies,
    upsert_tasks,
)

ADD_EPILOG = Text.from_markup(
    "[bold]Examples[/bold]\n\n"
    "  [cyan]evo stickies add 'Duyệt Decision #3259' --why 'Run #18366 đang chờ' "
    "--do 'evo-agents hub decision answer 3259' --expect 'Plan chạy tiếp' --color pink[/cyan]\n"
    "  [cyan]evo stickies add 'Review PR #52' --id pr-52 --do 'Mở PR và merge' --screen secondary[/cyan]\n"
    "  [cyan]evo stickies add 'Ghi chú nhanh' --body 'Gọi lại lúc 15h' --no-float[/cyan]"
)

BATCH_EPILOG = Text.from_markup(
    "[bold]Examples[/bold]\n\n"
    "  [cyan]evo stickies batch --file tasks.json --replace[/cyan]\n"
    "  [cyan]cat tasks.json | evo stickies batch --stdin --screen secondary[/cyan]"
)

COLOR_STYLES = {
    "yellow": "yellow",
    "pink": "magenta",
    "blue": "cyan",
    "green": "green",
    "purple": "bright_blue",
    "gray": "dim",
}


def _parse_batch_payload(raw_text: str, default_floating: bool, default_screen_width: int) -> list[StickyTask]:
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise click.UsageError(f"invalid JSON input: {exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("tasks"), list):
        records = data["tasks"]
    elif isinstance(data, list):
        records = data
    else:
        raise click.UsageError("JSON input must be a list of task objects or {'tasks': [...]}.")

    tasks: list[StickyTask] = []
    for idx, item in enumerate(records, start=1):
        if not isinstance(item, dict) or not str(item.get("title", "")).strip():
            raise click.UsageError(f"task #{idx} must be an object with a non-empty 'title'.")
        tasks.append(
            StickyTask(
                title=str(item["title"]).strip(),
                why=str(item.get("why", "")).strip(),
                action=str(item.get("do", item.get("action", ""))).strip(),
                expect=str(item.get("expect", "")).strip(),
                body=str(item.get("body", "")).strip(),
                note_id=str(item["id"]).strip() if item.get("id") else None,
                source=str(item.get("source", "")).strip(),
                color=str(item.get("color", "yellow")).strip(),
                floating=bool(item.get("float", item.get("floating", default_floating))),
                translucent=bool(item.get("translucent", False)),
                width=int(item.get("width", default_screen_width)),
                height=int(item["height"]) if item.get("height") is not None else None,
            )
        )
    return tasks


@click.group("stickies")
def stickies_group():
    """**Pin concise task cards** to macOS Stickies.app (one sticky per task).

    Writes `.rtfd` bundles and `.SavedStickiesState` directly so AI agents can
    pin tasks on screen without macOS Accessibility permissions.
    """


@stickies_group.command("add", epilog=ADD_EPILOG)
@click.argument("title")
@click.option("--why", "-w", default="", help="Why this task matters (Tại sao phải làm).")
@click.option("--do", "action", "-d", default="", help="Concrete action to take (Làm gì).")
@click.option("--expect", "-e", default="", help="Expected outcome once done (Kết quả mong đợi).")
@click.option("--body", "-b", default="", help="Optional extra plain-text lines.")
@click.option("--id", "note_id", default=None, help="Stable slug ID for idempotent updates and `done`.")
@click.option("--source", "-s", default="", help="Short origin label shown in footer (e.g. hub, agent).")
@click.option(
    "--color",
    "-c",
    default="yellow",
    type=click.Choice(list(STICKY_COLORS), case_sensitive=False),
    show_default=True,
    help="Sticky color (pink=urgent, yellow=task, blue=review, green=quick-win, purple=plan, gray=fyi).",
)
@click.option("--float/--no-float", "floating", default=True, show_default=True, help="Float sticky above windows.")
@click.option("--translucent", is_flag=True, help="Make the sticky window translucent.")
@click.option("--screen", default="primary", show_default=True, help="Target screen: primary, secondary, or index.")
@click.option(
    "--corner",
    default="top-right",
    type=click.Choice(list(CORNERS)),
    show_default=True,
    help="Corner where new stickies start tiling.",
)
@click.option("--width", default=DEFAULT_WIDTH, show_default=True, type=int, help="Sticky width in points.")
@click.option("--height", default=None, type=int, help="Override auto-calculated sticky height in points.")
@click.option("--no-reload", is_flag=True, help="Write files only without restarting Stickies.app.")
def add_cmd(
    title,
    why,
    action,
    expect,
    body,
    note_id,
    source,
    color,
    floating,
    translucent,
    screen,
    corner,
    width,
    height,
    no_reload,
):
    """Create or update one sticky note for a single task."""
    task = StickyTask(
        title=title,
        why=why,
        action=action,
        expect=expect,
        body=body,
        note_id=note_id,
        source=source,
        color=color,
        floating=floating,
        translucent=translucent,
        width=width,
        height=height,
    )
    try:
        records = upsert_tasks(
            [task],
            screen=screen,
            corner=corner,
            reload_app=not no_reload,
        )
    except StickiesError as exc:
        error(str(exc))
        raise SystemExit(1) from exc

    rec = records[0]
    success(f"pinned [accent]#{rec.note_id}[/accent] ({rec.color}) -> {rec.title}")


@stickies_group.command("batch", epilog=BATCH_EPILOG)
@click.option("--file", "-f", "file_path", type=click.Path(exists=True, dir_okay=False), help="JSON file of tasks.")
@click.option("--stdin", "use_stdin", is_flag=True, help="Read task JSON array from stdin.")
@click.option(
    "--replace",
    is_flag=True,
    help="Replace previously agent-managed stickies (keeps your manually created stickies).",
)
@click.option("--float/--no-float", "floating", default=True, show_default=True, help="Default Float on Top setting.")
@click.option("--screen", default="primary", show_default=True, help="Target screen: primary, secondary, or index.")
@click.option(
    "--corner",
    default="top-right",
    type=click.Choice(list(CORNERS)),
    show_default=True,
    help="Corner where stickies start tiling.",
)
@click.option("--width", default=DEFAULT_WIDTH, show_default=True, type=int, help="Default sticky width in points.")
@click.option("--no-reload", is_flag=True, help="Write files only without restarting Stickies.app.")
def batch_cmd(file_path, use_stdin, replace, floating, screen, corner, width, no_reload):
    """Pin multiple tasks in a single Stickies reload from JSON."""
    if bool(file_path) == bool(use_stdin):
        raise click.UsageError("pass exactly one of --file or --stdin.")
    raw = Path(file_path).read_text(encoding="utf-8") if file_path else sys.stdin.read()
    tasks = _parse_batch_payload(raw, default_floating=floating, default_screen_width=width)
    try:
        records = upsert_tasks(
            tasks,
            replace_managed=replace,
            screen=screen,
            corner=corner,
            reload_app=not no_reload,
        )
    except StickiesError as exc:
        error(str(exc))
        raise SystemExit(1) from exc

    success(f"pinned {len(records)} sticky note(s) on {screen} ({corner})")
    for rec in records:
        info(f"#{rec.note_id} [{rec.color}] {rec.title}")


@stickies_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Print machine-readable JSON.")
def list_cmd(as_json):
    """List open sticky notes on screen."""
    records = list_stickies()
    if as_json:
        payload = [
            {
                "id": rec.note_id,
                "uuid": rec.uuid,
                "title": rec.title,
                "preview": rec.preview,
                "color": rec.color,
                "floating": rec.floating,
                "managed": rec.managed,
                "source": rec.source,
            }
            for rec in records
        ]
        click.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    if not records:
        info("No sticky notes currently open.")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("ID", style="cyan")
    table.add_column("Color")
    table.add_column("Float")
    table.add_column("Owner")
    table.add_column("Title")
    for rec in records:
        color_style = COLOR_STYLES.get(rec.color, "white")
        label = f"#{rec.note_id}" if rec.note_id else rec.uuid[:8]
        owner = rec.source or ("agent" if rec.managed else "manual")
        table.add_row(
            label,
            f"[{color_style}]{rec.color}[/{color_style}]",
            "yes" if rec.floating else "no",
            owner,
            rec.title,
        )
    console.print(table)


@stickies_group.command("done")
@click.argument("targets", nargs=-1, required=True)
@click.option("--no-reload", is_flag=True, help="Update files only without restarting Stickies.app.")
def done_cmd(targets, no_reload):
    """Dismiss completed sticky notes by ID or UUID prefix."""
    try:
        removed, missing = remove_stickies(list(targets), reload_app=not no_reload)
    except StickiesError as exc:
        error(str(exc))
        raise SystemExit(1) from exc

    if removed:
        success(f"removed {len(removed)} sticky note(s): {', '.join(removed)}")
    for miss in missing:
        warning(f"sticky not found: {miss}")
    if not removed:
        raise SystemExit(1)


@stickies_group.command("clear")
@click.option("--all", "include_manual", is_flag=True, help="Also remove manually created stickies.")
@click.option("--no-reload", is_flag=True, help="Update files only without restarting Stickies.app.")
def clear_cmd(include_manual, no_reload):
    """Remove agent-created sticky notes (preserves manual notes unless --all)."""
    try:
        count = clear_stickies(include_manual=include_manual, reload_app=not no_reload)
    except StickiesError as exc:
        error(str(exc))
        raise SystemExit(1) from exc

    if count:
        success(f"cleared {count} sticky note(s)")
    else:
        info("No matching sticky notes to clear.")


@stickies_group.command("tile")
@click.option("--screen", default="primary", show_default=True, help="Target screen: primary, secondary, or index.")
@click.option(
    "--corner",
    default="top-right",
    type=click.Choice(list(CORNERS)),
    show_default=True,
    help="Corner where stickies start tiling.",
)
@click.option("--no-reload", is_flag=True, help="Update files only without restarting Stickies.app.")
def tile_cmd(screen, corner, no_reload):
    """Arrange all open stickies cleanly along one screen edge."""
    try:
        count = tile_stickies(screen=screen, corner=corner, reload_app=not no_reload)
    except StickiesError as exc:
        error(str(exc))
        raise SystemExit(1) from exc

    if count:
        success(f"tiled {count} sticky note(s) on {screen} ({corner})")
    else:
        info("No sticky notes to tile.")


@stickies_group.command("show")
def show_cmd():
    """Open and bring Stickies.app to the front."""
    try:
        show_stickies()
    except StickiesError as exc:
        error(str(exc))
        raise SystemExit(1) from exc
    success("opened Stickies.app")
