import json
import plistlib
from datetime import datetime

from click.testing import CliRunner

from evo_cli.cli import cli
from evo_cli.stickies import (
    ScreenRect,
    StickiesError,
    StickyTask,
    build_task_rtf,
    clear_stickies,
    list_stickies,
    remove_stickies,
    rtf_escape,
    tile_stickies,
    upsert_tasks,
)
from evo_cli.stickies.core import _decode_rtf_python, _parse_frame, compute_next_frame


def test_rtf_escape_preserves_vietnamese_and_specials():
    raw = r"Tại sao: {A\B} -> kết quả"
    escaped = rtf_escape(raw)
    assert r"\{A\\B\}" in escaped
    assert escaped.isascii()
    decoded = _decode_rtf_python(r"{\rtf1 " + escaped + "}")
    assert "Tại sao:" in decoded
    assert "kết quả" in decoded


def test_build_task_rtf_formats_structured_fields():
    task = StickyTask(
        title="Duyệt Decision #3259",
        why="Run #18366 đang chờ chọn option",
        action="Chạy evo-agents hub decision answer 3259",
        expect="Plan curator-103 chạy tiếp",
        note_id="decision-3259",
        source="hub",
        color="pink",
    )
    rtf = build_task_rtf(task, now=datetime(2026, 12, 9, 1, 30))
    assert rtf.isascii()
    text = _decode_rtf_python(rtf)
    assert "Duyệt Decision #3259" in text
    assert "Tại sao:" in text
    assert "Làm gì:" in text
    assert "Kết quả:" in text
    assert "#decision-3259 | hub | 09/12 01:30" in text


def test_upsert_list_update_and_done_preserve_manual_notes(tmp_path):
    stickies_dir = tmp_path / "Stickies"
    meta_file = tmp_path / "meta.json"
    stickies_dir.mkdir()

    manual_uuid = "11111111-2222-3333-4444-555555555555"
    manual_rtfd = stickies_dir / f"{manual_uuid}.rtfd"
    manual_rtfd.mkdir()
    (manual_rtfd / "TXT.rtf").write_text(r"{\rtf1 Manual note}", encoding="ascii")
    manual_entry = {
        "UUID": manual_uuid,
        "Frame": "{{50, 50}, {300, 200}}",
        "ExpandedSize": "{300, 200}",
        "ExpandFrameY": 0,
        "Floating": False,
        "Translucent": False,
        "SpellCheckingTypes": 9155,
    }
    with open(stickies_dir / ".SavedStickiesState", "wb") as handle:
        plistlib.dump([manual_entry], handle, fmt=plistlib.FMT_BINARY)

    screens = [ScreenRect(0.0, 0.0, 2560.0, 1410.0)]
    created = upsert_tasks(
        [
            StickyTask(
                title="Task A",
                why="Context A",
                action="Do A",
                expect="Result A",
                note_id="task-a",
                color="pink",
            ),
            StickyTask(
                title="Task B",
                why="Context B",
                action="Do B",
                expect="Result B",
                note_id="task-b",
                color="blue",
            ),
        ],
        reload_app=False,
        stickies_dir=stickies_dir,
        meta_file=meta_file,
        screens=screens,
    )
    assert len(created) == 2
    assert created[0].frame != created[1].frame

    listed = list_stickies(stickies_dir=stickies_dir, meta_file=meta_file)
    assert len(listed) == 3
    assert sum(1 for r in listed if r.managed) == 2
    assert sum(1 for r in listed if not r.managed) == 1

    updated = upsert_tasks(
        [
            StickyTask(
                title="Task A updated",
                why="New why",
                action="New action",
                expect="New expect",
                note_id="task-a",
                color="green",
            )
        ],
        reload_app=False,
        stickies_dir=stickies_dir,
        meta_file=meta_file,
        screens=screens,
    )
    assert updated[0].uuid == created[0].uuid
    assert updated[0].color == "green"
    assert len(list_stickies(stickies_dir=stickies_dir, meta_file=meta_file)) == 3

    removed, missing = remove_stickies(
        ["task-a", "nope"], reload_app=False, stickies_dir=stickies_dir, meta_file=meta_file
    )
    assert removed == ["task-a"]
    assert missing == ["nope"]
    assert len(list_stickies(stickies_dir=stickies_dir, meta_file=meta_file)) == 2

    cleared = clear_stickies(include_manual=False, reload_app=False, stickies_dir=stickies_dir, meta_file=meta_file)
    assert cleared == 1
    remaining = list_stickies(stickies_dir=stickies_dir, meta_file=meta_file)
    assert len(remaining) == 1
    assert remaining[0].uuid == manual_uuid


def test_batch_replace_preserves_manual_and_tiles_cleanly(tmp_path):
    stickies_dir = tmp_path / "Stickies"
    meta_file = tmp_path / "meta.json"
    screens = [ScreenRect(0.0, 0.0, 1920.0, 1080.0)]

    upsert_tasks(
        [StickyTask(title="Old", action="Old do", note_id="old")],
        reload_app=False,
        stickies_dir=stickies_dir,
        meta_file=meta_file,
        screens=screens,
    )
    upsert_tasks(
        [
            StickyTask(title="New 1", action="Do 1", note_id="n1"),
            StickyTask(title="New 2", action="Do 2", note_id="n2"),
        ],
        replace_managed=True,
        reload_app=False,
        stickies_dir=stickies_dir,
        meta_file=meta_file,
        screens=screens,
    )
    listed = list_stickies(stickies_dir=stickies_dir, meta_file=meta_file)
    assert [r.note_id for r in listed] == ["n1", "n2"]

    count = tile_stickies(
        screen="primary",
        corner="top-left",
        reload_app=False,
        stickies_dir=stickies_dir,
        screens=screens,
    )
    assert count == 2
    tiled = list_stickies(stickies_dir=stickies_dir, meta_file=meta_file)
    assert tiled[0].frame[0] == 20.0
    assert tiled[1].frame[1] < tiled[0].frame[1]


def test_compute_next_frame_wraps_columns():
    screen = ScreenRect(0.0, 0.0, 1000.0, 500.0)
    frames = []
    for _ in range(4):
        frame = compute_next_frame(frames, screen, 300, 200, corner="top-right")
        frames.append(frame)
    xs = {f[0] for f in frames}
    assert len(xs) == 2
    assert _parse_frame("{{10, 20}, {300, 200}}") == (10.0, 20.0, 300.0, 200.0)


def test_invalid_color_raises(tmp_path):
    try:
        upsert_tasks(
            [StickyTask(title="Bad", color="neon")],
            reload_app=False,
            stickies_dir=tmp_path,
            meta_file=tmp_path / "m.json",
            screens=[ScreenRect(0.0, 0.0, 1440.0, 900.0)],
        )
    except StickiesError as exc:
        assert "unsupported color" in str(exc)
    else:
        raise AssertionError("expected StickiesError")


def test_cli_add_batch_list_done_clear(monkeypatch, tmp_path):
    stickies_dir = tmp_path / "Stickies"
    meta_file = tmp_path / "meta.json"
    monkeypatch.setattr("evo_cli.stickies.core.DEFAULT_STICKIES_DIR", stickies_dir)
    monkeypatch.setattr("evo_cli.stickies.core.DEFAULT_META_FILE", meta_file)
    monkeypatch.setattr(
        "evo_cli.stickies.core.detect_screens",
        lambda: [ScreenRect(0.0, 0.0, 2560.0, 1410.0)],
    )

    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "stickies",
            "add",
            "Duyệt PR #52",
            "--why",
            "Cần ship CLI",
            "--do",
            "Review diff",
            "--expect",
            "Merge main",
            "--id",
            "pr-52",
            "--color",
            "pink",
            "--no-reload",
        ],
    )
    assert res.exit_code == 0, res.output

    batch_json = json.dumps(
        [
            {
                "id": "hub-1",
                "title": "Check inbox",
                "why": "2 decisions waiting",
                "do": "evo-agents hub inbox",
                "expect": "Unblock runs",
                "color": "yellow",
            }
        ]
    )
    res = runner.invoke(cli, ["stickies", "batch", "--stdin", "--no-reload"], input=batch_json)
    assert res.exit_code == 0, res.output

    res = runner.invoke(cli, ["stickies", "list", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert {item["id"] for item in data} == {"pr-52", "hub-1"}

    res = runner.invoke(cli, ["stickies", "done", "pr-52", "--no-reload"])
    assert res.exit_code == 0, res.output

    res = runner.invoke(cli, ["stickies", "clear", "--no-reload"])
    assert res.exit_code == 0, res.output

    res = runner.invoke(cli, ["stickies", "list", "--json"])
    assert json.loads(res.output) == []
