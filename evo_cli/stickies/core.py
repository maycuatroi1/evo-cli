"""Manage macOS Stickies notes programmatically without Accessibility permissions."""

from __future__ import annotations

import json
import math
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DEFAULT_STICKIES_DIR = Path.home() / "Library/Containers/com.apple.Stickies/Data/Library/Stickies"
DEFAULT_META_FILE = Path.home() / ".evo/stickies.json"
STATE_FILENAME = ".SavedStickiesState"
DEFAULT_SPELL_CHECKING_TYPES = 9155
DEFAULT_WIDTH = 340
MIN_HEIGHT = 170
MAX_HEIGHT = 360
MARGIN_PX = 20
GAP_PX = 12
CORNERS = ("top-right", "top-left", "bottom-right", "bottom-left")


class StickiesError(RuntimeError):
    pass


def _rgba(r: float, g: float, b: float, a: float = 1.0) -> dict[str, float]:
    return {"Alpha": a, "Red": r, "Green": g, "Blue": b}


# Exact sRGB palettes from /System/Applications/Stickies.app Assets.car.
STICKY_COLORS: dict[str, dict[str, dict[str, float]]] = {
    "yellow": {
        "StickyColor": _rgba(0.996078431372549, 0.9568627450980393, 0.611764705882353),
        "SpineColor": _rgba(0.996078431372549, 0.9176470588235294, 0.23921568627450981),
        "ControlColor": _rgba(0.8588235294117647, 0.7725490196078432, 0.011764705882352941),
        "HighlightColor": _rgba(0.7372549019607844, 0.6627450980392157, 0.00784313725490196),
    },
    "pink": {
        "StickyColor": _rgba(1.0, 0.7803921568627451, 0.7803921568627451),
        "SpineColor": _rgba(1.0, 0.6980392156862745, 0.6980392156862745),
        "ControlColor": _rgba(0.9725490196078431, 0.4980392156862745, 0.4980392156862745),
        "HighlightColor": _rgba(0.8862745098039215, 0.4588235294117647, 0.4588235294117647),
    },
    "blue": {
        "StickyColor": _rgba(0.6784313725490196, 0.9568627450980393, 1.0),
        "SpineColor": _rgba(0.5372549019607843, 0.9411764705882353, 1.0),
        "ControlColor": _rgba(0.1411764705882353, 0.8156862745098039, 0.9137254901960784),
        "HighlightColor": _rgba(0.00784313725490196, 0.7372549019607844, 0.8431372549019608),
    },
    "green": {
        "StickyColor": _rgba(0.6980392156862745, 1.0, 0.6313725490196078),
        "SpineColor": _rgba(0.5137254901960784, 0.996078431372549, 0.5137254901960784),
        "ControlColor": _rgba(0.3176470588235294, 0.7333333333333333, 0.3176470588235294),
        "HighlightColor": _rgba(0.2823529411764706, 0.6352941176470588, 0.2823529411764706),
    },
    "purple": {
        "StickyColor": _rgba(0.7137254901960784, 0.792156862745098, 1.0),
        "SpineColor": _rgba(0.6078431372549019, 0.7137254901960784, 0.996078431372549),
        "ControlColor": _rgba(0.49019607843137253, 0.6078431372549019, 0.9215686274509803),
        "HighlightColor": _rgba(0.4588235294117647, 0.5686274509803921, 0.8627450980392157),
    },
    "gray": {
        "StickyColor": _rgba(0.9333333333333333, 0.9333333333333333, 0.9333333333333333),
        "SpineColor": _rgba(0.8549019607843137, 0.8549019607843137, 0.8549019607843137),
        "ControlColor": _rgba(0.6588235294117647, 0.6588235294117647, 0.6588235294117647),
        "HighlightColor": _rgba(0.6196078431372549, 0.6196078431372549, 0.6196078431372549),
    },
}

_FRAME_RE = re.compile(
    r"\{\{\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\}\s*,\s*\{\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\}\}"
)


@dataclass
class ScreenRect:
    x: float
    y: float
    width: float
    height: float


@dataclass
class StickyTask:
    title: str
    why: str = ""
    action: str = ""
    expect: str = ""
    body: str = ""
    note_id: str | None = None
    source: str = ""
    color: str = "yellow"
    floating: bool = True
    translucent: bool = False
    width: int = DEFAULT_WIDTH
    height: int | None = None


@dataclass
class StickyRecord:
    uuid: str
    note_id: str | None
    title: str
    preview: str
    color: str
    floating: bool
    translucent: bool
    managed: bool
    source: str
    frame: tuple[float, float, float, float] | None


def rtf_escape(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if ch in ("\\", "{", "}"):
            out.append("\\" + ch)
        elif ch == "\r":
            continue
        elif ch == "\n":
            out.append("\\line ")
        elif code < 128:
            out.append(ch)
        else:
            raw = ch.encode("utf-16-le")
            for idx in range(0, len(raw), 2):
                signed = int.from_bytes(raw[idx : idx + 2], "little", signed=True)
                out.append(f"\\u{signed}?")
    return "".join(out)


def _normalize_color(color: str) -> str:
    normalized = (color or "yellow").strip().lower()
    if normalized == "grey":
        normalized = "gray"
    if normalized not in STICKY_COLORS:
        choices = ", ".join(STICKY_COLORS)
        raise StickiesError(f"unsupported color '{color}'; choose from: {choices}")
    return normalized


def build_task_rtf(task: StickyTask, now: datetime | None = None) -> str:
    parts = [
        r"{\rtf1\ansi\ansicpg1252\cocoartf2822\cocoasubrtf500",
        r"{\fonttbl\f0\fnil\fcharset0 HelveticaNeue;\f1\fnil\fcharset0 HelveticaNeue-Bold;}",
        r"{\colortbl;\red0\green0\blue0;\red95\green95\blue95;}",
        r"\pard\tx560\tx1120\pardirnatural\partightenfactor0",
        r"\f1\b\fs28 \cf1 " + rtf_escape(task.title.strip()) + r"\b0\fs24\par",
    ]

    structured_rows = [
        ("Tại sao:", task.why.strip()),
        ("Làm gì:", task.action.strip()),
        ("Kết quả:", task.expect.strip()),
    ]
    has_structured = any(value for _, value in structured_rows)

    if has_structured:
        parts.append(r"\par")
        for label, value in structured_rows:
            if not value:
                continue
            parts.append(r"\f1\b \cf1 " + rtf_escape(label) + r"\b0\f0  " + rtf_escape(value) + r"\par")

    if task.body.strip():
        parts.append(r"\par")
        parts.append(r"\f0\fs24 \cf1 " + rtf_escape(task.body.strip()) + r"\par")

    stamp = (now or datetime.now()).strftime("%d/%m %H:%M")
    footer_bits = []
    if task.note_id:
        footer_bits.append(f"#{task.note_id}")
    if task.source:
        footer_bits.append(task.source)
    footer_bits.append(stamp)
    parts.append(r"\par\f0\fs18 \cf2 " + rtf_escape(" | ".join(footer_bits)))
    parts.append("}")
    return "".join(parts)


def estimate_height(task: StickyTask, width: int = DEFAULT_WIDTH) -> int:
    if task.height is not None:
        return max(120, int(task.height))
    chars_per_line = max(24, int((width - 36) / 7.2))
    lines = max(1, math.ceil(len(task.title.strip()) / max(18, int(chars_per_line * 0.85)))) + 1
    for prefix, value in (("Tại sao: ", task.why), ("Làm gì: ", task.action), ("Kết quả: ", task.expect)):
        text = value.strip()
        if not text:
            continue
        for seg in text.splitlines() or [""]:
            lines += max(1, math.ceil((len(prefix) + len(seg)) / chars_per_line))
    if task.body.strip():
        lines += 1
        for seg in task.body.strip().splitlines():
            lines += max(1, math.ceil(max(1, len(seg)) / chars_per_line))
    lines += 2
    estimated = 42 + lines * 21
    return max(MIN_HEIGHT, min(MAX_HEIGHT, estimated))


def _format_frame(x: float, y: float, width: float, height: float) -> str:
    return f"{{{{{int(round(x))}, {int(round(y))}}}, {{{int(round(width))}, {int(round(height))}}}}}"


def _parse_frame(frame_str: str | None) -> tuple[float, float, float, float] | None:
    if not frame_str:
        return None
    match = _FRAME_RE.match(frame_str.strip())
    if not match:
        return None
    return tuple(float(group) for group in match.groups())


def _rects_overlap(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float], pad: float = 4.0
) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return not (ax + aw + pad <= bx or bx + bw + pad <= ax or ay + ah + pad <= by or by + bh + pad <= ay)


def detect_screens() -> list[ScreenRect]:
    fallback = [ScreenRect(0.0, 0.0, 1440.0, 875.0)]
    if sys.platform != "darwin" or not shutil.which("osascript"):
        return fallback
    script = (
        'ObjC.import("AppKit");'
        "var out=[];var ss=$.NSScreen.screens;"
        "for(var i=0;i<ss.count;i++){"
        "var v=ss.objectAtIndex(i).visibleFrame;"
        "out.push({x:v.origin.x,y:v.origin.y,width:v.size.width,height:v.size.height});}"
        "JSON.stringify(out);"
    )
    res = subprocess.run(
        ["osascript", "-l", "JavaScript", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return fallback
    try:
        items = json.loads(res.stdout.strip())
    except ValueError:
        return fallback
    screens = [
        ScreenRect(float(i["x"]), float(i["y"]), float(i["width"]), float(i["height"]))
        for i in items
        if isinstance(i, dict)
    ]
    return screens or fallback


def select_screen(screen_spec: str | int = "primary", screens: list[ScreenRect] | None = None) -> ScreenRect:
    available = screens if screens is not None else detect_screens()
    if isinstance(screen_spec, int):
        idx = max(0, min(screen_spec, len(available) - 1))
        return available[idx]
    spec = str(screen_spec).strip().lower()
    if spec in ("primary", "main", "0"):
        return available[0]
    if spec in ("secondary", "second", "1"):
        return available[1] if len(available) > 1 else available[0]
    if spec.isdigit():
        idx = max(0, min(int(spec), len(available) - 1))
        return available[idx]
    raise StickiesError(f"unsupported screen '{screen_spec}'; use primary, secondary, or a screen index")


def compute_next_frame(
    existing_frames: list[tuple[float, float, float, float]],
    screen: ScreenRect,
    width: int,
    height: int,
    corner: str = "top-right",
    margin: int = MARGIN_PX,
    gap: int = GAP_PX,
) -> tuple[float, float, float, float]:
    if corner not in CORNERS:
        raise StickiesError(f"unsupported corner '{corner}'; choose from: {', '.join(CORNERS)}")

    from_right = corner.endswith("right")
    from_top = corner.startswith("top")

    max_cols = max(1, int((screen.width - 2 * margin + gap) // (width + gap)))
    step_y = height + gap
    max_rows = max(1, int((screen.height - 2 * margin + gap) // step_y))

    for col in range(max_cols):
        if from_right:
            x = screen.x + screen.width - margin - width - col * (width + gap)
        else:
            x = screen.x + margin + col * (width + gap)

        for row in range(max_rows):
            if from_top:
                y = screen.y + screen.height - margin - height - row * step_y
            else:
                y = screen.y + margin + row * step_y

            candidate = (x, y, float(width), float(height))
            if not any(_rects_overlap(candidate, existing) for existing in existing_frames):
                return candidate

    offset = (len(existing_frames) % 8) * 24
    base_x = screen.x + screen.width - margin - width - offset if from_right else screen.x + margin + offset
    base_y = screen.y + screen.height - margin - height - offset if from_top else screen.y + margin + offset
    return (base_x, base_y, float(width), float(height))


def detect_color_name(entry: dict) -> str:
    color = entry.get("StickyColor")
    if not isinstance(color, dict):
        return "yellow"
    r = float(color.get("Red", 0.0))
    g = float(color.get("Green", 0.0))
    b = float(color.get("Blue", 0.0))
    best_name = "yellow"
    best_dist = float("inf")
    for name, palette in STICKY_COLORS.items():
        ref = palette["StickyColor"]
        dist = (r - ref["Red"]) ** 2 + (g - ref["Green"]) ** 2 + (b - ref["Blue"]) ** 2
        if dist < best_dist:
            best_dist = dist
            best_name = name
    return best_name


def _decode_rtf_python(rtf: str) -> str:
    def _u_replace(match: re.Match) -> str:
        val = int(match.group(1))
        if val < 0:
            val += 65536
        return chr(val)

    text = re.sub(r"\{\\(?:fonttbl|colortbl|expandedcolortbl|stylesheet|info)[^{}]*(?:\{[^{}]*\}[^{}]*)*\}", "", rtf)
    text = re.sub(r"\\u(-?\d+)\?", _u_replace, text)
    text = re.sub(r"\\(?:par|line)\b\s?", "\n", text)
    text = text.replace("\\{", "{").replace("\\}", "}").replace("\\\\", "\\")
    text = re.sub(r"\\[a-zA-Z]+-?\d*\s?", "", text)
    text = text.replace("{", "").replace("}", "")
    return text.strip()


def extract_rtf_text(rtf_path: Path) -> str:
    if not rtf_path.exists():
        return ""
    if sys.platform == "darwin" and shutil.which("textutil"):
        res = subprocess.run(
            ["textutil", "-convert", "txt", "-stdout", str(rtf_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    return _decode_rtf_python(rtf_path.read_text(encoding="utf-8", errors="replace"))


def _read_state(stickies_dir: Path) -> list[dict]:
    state_file = stickies_dir / STATE_FILENAME
    if not state_file.exists():
        return []
    with open(state_file, "rb") as handle:
        data = plistlib.load(handle)
    return data if isinstance(data, list) else []


def _write_state_atomic(stickies_dir: Path, entries: list[dict]) -> None:
    stickies_dir.mkdir(parents=True, exist_ok=True)
    state_file = stickies_dir / STATE_FILENAME
    with tempfile.NamedTemporaryFile(dir=stickies_dir, prefix=".SavedStickiesState.", delete=False) as tmp:
        plistlib.dump(entries, tmp, fmt=plistlib.FMT_BINARY)
        tmp_path = Path(tmp.name)
    tmp_path.replace(state_file)


def _read_meta(meta_file: Path) -> dict[str, dict]:
    if not meta_file.exists():
        return {}
    try:
        raw = json.loads(meta_file.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    notes = raw.get("notes") if isinstance(raw, dict) else None
    return notes if isinstance(notes, dict) else {}


def _write_meta(meta_file: Path, notes: dict[str, dict]) -> None:
    meta_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "notes": notes}
    meta_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _reconcile_meta(entries: list[dict], stickies_dir: Path, meta: dict[str, dict]) -> dict[str, dict]:
    live_uuids = {
        str(entry["UUID"])
        for entry in entries
        if isinstance(entry, dict) and entry.get("UUID") and (stickies_dir / f"{entry['UUID']}.rtfd").exists()
    }
    return {note_id: info for note_id, info in meta.items() if info.get("uuid") in live_uuids}


def is_stickies_running() -> bool:
    if sys.platform != "darwin":
        return False
    res = subprocess.run(["pgrep", "-x", "Stickies"], capture_output=True, check=False)
    return res.returncode == 0


def quit_stickies(timeout: float = 4.0) -> None:
    if sys.platform != "darwin" or not is_stickies_running():
        return
    subprocess.run(
        ["osascript", "-e", 'tell application "Stickies" to quit'],
        capture_output=True,
        check=False,
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_stickies_running():
            return
        time.sleep(0.1)
    raise StickiesError("Stickies.app did not exit cleanly within timeout")


def launch_stickies(activate: bool = False) -> None:
    if sys.platform != "darwin":
        raise StickiesError("Stickies.app is only available on macOS")
    cmd = ["open", "-a", "Stickies"] if activate else ["open", "-g", "-a", "Stickies"]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise StickiesError(f"failed to launch Stickies.app: {(res.stderr or '').strip()}")


def show_stickies() -> None:
    launch_stickies(activate=True)


def _write_rtfd(stickies_dir: Path, note_uuid: str, rtf_content: str) -> None:
    rtfd_dir = stickies_dir / f"{note_uuid}.rtfd"
    rtfd_dir.mkdir(parents=True, exist_ok=True)
    (rtfd_dir / "TXT.rtf").write_text(rtf_content, encoding="ascii")


def _remove_rtfd(stickies_dir: Path, note_uuid: str) -> None:
    rtfd_dir = stickies_dir / f"{note_uuid}.rtfd"
    if rtfd_dir.exists():
        shutil.rmtree(rtfd_dir)


def _build_state_entry(
    note_uuid: str,
    frame: tuple[float, float, float, float],
    color_name: str,
    floating: bool,
    translucent: bool,
) -> dict:
    x, y, width, height = frame
    palette = STICKY_COLORS[color_name]
    return {
        "UUID": note_uuid,
        "Frame": _format_frame(x, y, width, height),
        "ExpandedSize": f"{{{int(round(width))}, {int(round(height))}}}",
        "ExpandFrameY": 0,
        "Floating": bool(floating),
        "Translucent": bool(translucent),
        "SpellCheckingTypes": DEFAULT_SPELL_CHECKING_TYPES,
        **palette,
    }


def _slugify_id(title: str, existing: set[str]) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:24] or "task"
    candidate = slug
    counter = 2
    while candidate in existing:
        candidate = f"{slug}-{counter}"
        counter += 1
    return candidate


def upsert_tasks(
    tasks: list[StickyTask],
    *,
    replace_managed: bool = False,
    screen: str | int = "primary",
    corner: str = "top-right",
    reload_app: bool = True,
    stickies_dir: Path | None = None,
    meta_file: Path | None = None,
    screens: list[ScreenRect] | None = None,
) -> list[StickyRecord]:
    if not tasks:
        raise StickiesError("at least one task is required")

    target_dir = stickies_dir or DEFAULT_STICKIES_DIR
    target_meta = meta_file or DEFAULT_META_FILE

    if reload_app:
        quit_stickies()

    entries = [
        entry
        for entry in _read_state(target_dir)
        if isinstance(entry, dict) and entry.get("UUID") and (target_dir / f"{entry['UUID']}.rtfd").exists()
    ]
    meta = _reconcile_meta(entries, target_dir, _read_meta(target_meta))

    if replace_managed:
        managed_uuids = {info["uuid"] for info in meta.values() if info.get("uuid")}
        for old_uuid in managed_uuids:
            _remove_rtfd(target_dir, old_uuid)
        entries = [entry for entry in entries if entry.get("UUID") not in managed_uuids]
        meta = {}

    entry_by_uuid = {str(entry["UUID"]): entry for entry in entries}
    existing_frames = [frame for entry in entries if (frame := _parse_frame(entry.get("Frame"))) is not None]
    screen_rect = select_screen(screen, screens=screens)

    created_records: list[StickyRecord] = []
    for task in tasks:
        color_name = _normalize_color(task.color)
        note_id = task.note_id.strip() if task.note_id else _slugify_id(task.title, set(meta.keys()))
        task_with_id = StickyTask(
            title=task.title,
            why=task.why,
            action=task.action,
            expect=task.expect,
            body=task.body,
            note_id=note_id,
            source=task.source,
            color=color_name,
            floating=task.floating,
            translucent=task.translucent,
            width=task.width,
            height=task.height,
        )

        height = estimate_height(task_with_id, task_with_id.width)
        existing_info = meta.get(note_id)
        existing_uuid = existing_info.get("uuid") if existing_info else None

        if existing_uuid and existing_uuid in entry_by_uuid:
            note_uuid = existing_uuid
            prev_frame = _parse_frame(entry_by_uuid[note_uuid].get("Frame"))
            if prev_frame is not None:
                frame = (prev_frame[0], prev_frame[1], float(task_with_id.width), float(height))
            else:
                frame = compute_next_frame(existing_frames, screen_rect, task_with_id.width, height, corner=corner)
                existing_frames.append(frame)
            updated_entry = _build_state_entry(
                note_uuid, frame, color_name, task_with_id.floating, task_with_id.translucent
            )
            entries = [updated_entry if str(e["UUID"]) == note_uuid else e for e in entries]
            entry_by_uuid[note_uuid] = updated_entry
        else:
            note_uuid = str(uuid.uuid4()).upper()
            frame = compute_next_frame(existing_frames, screen_rect, task_with_id.width, height, corner=corner)
            existing_frames.append(frame)
            new_entry = _build_state_entry(
                note_uuid, frame, color_name, task_with_id.floating, task_with_id.translucent
            )
            entries.append(new_entry)
            entry_by_uuid[note_uuid] = new_entry

        _write_rtfd(target_dir, note_uuid, build_task_rtf(task_with_id))
        meta[note_id] = {
            "uuid": note_uuid,
            "title": task_with_id.title.strip(),
            "source": task_with_id.source,
            "color": color_name,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        created_records.append(
            StickyRecord(
                uuid=note_uuid,
                note_id=note_id,
                title=task_with_id.title.strip(),
                preview=task_with_id.action.strip() or task_with_id.why.strip() or task_with_id.body.strip(),
                color=color_name,
                floating=task_with_id.floating,
                translucent=task_with_id.translucent,
                managed=True,
                source=task_with_id.source,
                frame=frame,
            )
        )

    _write_state_atomic(target_dir, entries)
    _write_meta(target_meta, meta)

    if reload_app:
        launch_stickies(activate=False)

    return created_records


def list_stickies(
    *,
    stickies_dir: Path | None = None,
    meta_file: Path | None = None,
) -> list[StickyRecord]:
    target_dir = stickies_dir or DEFAULT_STICKIES_DIR
    target_meta = meta_file or DEFAULT_META_FILE

    entries = [
        entry
        for entry in _read_state(target_dir)
        if isinstance(entry, dict) and entry.get("UUID") and (target_dir / f"{entry['UUID']}.rtfd").exists()
    ]
    meta = _reconcile_meta(entries, target_dir, _read_meta(target_meta))
    if target_meta.exists():
        _write_meta(target_meta, meta)

    by_uuid = {info["uuid"]: (note_id, info) for note_id, info in meta.items() if info.get("uuid")}
    records: list[StickyRecord] = []
    for entry in entries:
        note_uuid = str(entry["UUID"])
        text = extract_rtf_text(target_dir / f"{note_uuid}.rtfd" / "TXT.rtf")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        managed_pair = by_uuid.get(note_uuid)
        note_id = managed_pair[0] if managed_pair else None
        source = str(managed_pair[1].get("source", "")) if managed_pair else ""
        title = (managed_pair[1].get("title") if managed_pair else None) or (lines[0] if lines else "(empty)")
        preview = " | ".join(lines[1:3]) if len(lines) > 1 else ""
        records.append(
            StickyRecord(
                uuid=note_uuid,
                note_id=note_id,
                title=title,
                preview=preview,
                color=detect_color_name(entry),
                floating=bool(entry.get("Floating", False)),
                translucent=bool(entry.get("Translucent", False)),
                managed=managed_pair is not None,
                source=source,
                frame=_parse_frame(entry.get("Frame")),
            )
        )
    return records


def remove_stickies(
    targets: list[str],
    *,
    reload_app: bool = True,
    stickies_dir: Path | None = None,
    meta_file: Path | None = None,
) -> tuple[list[str], list[str]]:
    target_dir = stickies_dir or DEFAULT_STICKIES_DIR
    target_meta = meta_file or DEFAULT_META_FILE

    if reload_app:
        quit_stickies()

    entries = [
        entry
        for entry in _read_state(target_dir)
        if isinstance(entry, dict) and entry.get("UUID") and (target_dir / f"{entry['UUID']}.rtfd").exists()
    ]
    meta = _reconcile_meta(entries, target_dir, _read_meta(target_meta))

    uuids_to_remove: set[str] = set()
    removed_labels: list[str] = []
    missing: list[str] = []

    live_uuids = [str(entry["UUID"]) for entry in entries]
    for raw_target in targets:
        needle = raw_target.strip().lstrip("#")
        matched_uuid: str | None = None
        if needle in meta:
            matched_uuid = meta[needle]["uuid"]
        else:
            matches = [uid for uid in live_uuids if uid.lower().startswith(needle.lower())]
            if len(matches) == 1:
                matched_uuid = matches[0]
            elif len(matches) > 1:
                raise StickiesError(f"ambiguous target '{raw_target}' matches multiple notes")
        if matched_uuid:
            uuids_to_remove.add(matched_uuid)
            removed_labels.append(needle)
        else:
            missing.append(raw_target)

    for note_uuid in uuids_to_remove:
        _remove_rtfd(target_dir, note_uuid)

    entries = [entry for entry in entries if str(entry["UUID"]) not in uuids_to_remove]
    meta = {nid: info for nid, info in meta.items() if info.get("uuid") not in uuids_to_remove}

    _write_state_atomic(target_dir, entries)
    _write_meta(target_meta, meta)

    if reload_app and entries:
        launch_stickies(activate=False)

    return removed_labels, missing


def clear_stickies(
    *,
    include_manual: bool = False,
    reload_app: bool = True,
    stickies_dir: Path | None = None,
    meta_file: Path | None = None,
) -> int:
    target_dir = stickies_dir or DEFAULT_STICKIES_DIR
    target_meta = meta_file or DEFAULT_META_FILE

    if reload_app:
        quit_stickies()

    entries = [
        entry
        for entry in _read_state(target_dir)
        if isinstance(entry, dict) and entry.get("UUID") and (target_dir / f"{entry['UUID']}.rtfd").exists()
    ]
    meta = _reconcile_meta(entries, target_dir, _read_meta(target_meta))

    if include_manual:
        uuids_to_remove = {str(entry["UUID"]) for entry in entries}
    else:
        uuids_to_remove = {info["uuid"] for info in meta.values() if info.get("uuid")}

    for note_uuid in uuids_to_remove:
        _remove_rtfd(target_dir, note_uuid)

    remaining = [entry for entry in entries if str(entry["UUID"]) not in uuids_to_remove]
    remaining_meta = {nid: info for nid, info in meta.items() if info.get("uuid") not in uuids_to_remove}

    _write_state_atomic(target_dir, remaining)
    _write_meta(target_meta, remaining_meta)

    if reload_app and remaining:
        launch_stickies(activate=False)

    return len(uuids_to_remove)


def tile_stickies(
    *,
    screen: str | int = "primary",
    corner: str = "top-right",
    reload_app: bool = True,
    stickies_dir: Path | None = None,
    screens: list[ScreenRect] | None = None,
) -> int:
    target_dir = stickies_dir or DEFAULT_STICKIES_DIR

    if reload_app:
        quit_stickies()

    entries = [
        entry
        for entry in _read_state(target_dir)
        if isinstance(entry, dict) and entry.get("UUID") and (target_dir / f"{entry['UUID']}.rtfd").exists()
    ]
    if not entries:
        return 0

    screen_rect = select_screen(screen, screens=screens)
    placed: list[tuple[float, float, float, float]] = []
    updated: list[dict] = []
    for entry in entries:
        parsed = _parse_frame(entry.get("Frame"))
        width = int(round(parsed[2])) if parsed else DEFAULT_WIDTH
        height = int(round(parsed[3])) if parsed else 220
        frame = compute_next_frame(placed, screen_rect, width, height, corner=corner)
        placed.append(frame)
        new_entry = dict(entry)
        new_entry["Frame"] = _format_frame(*frame)
        new_entry["ExpandedSize"] = f"{{{width}, {height}}}"
        updated.append(new_entry)

    _write_state_atomic(target_dir, updated)

    if reload_app:
        launch_stickies(activate=False)

    return len(updated)
