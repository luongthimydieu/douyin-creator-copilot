from __future__ import annotations

import csv
import io

from ..workflow import generation_inputs, load_manifest


def asset_rows(slug: str) -> list[dict]:
    episode, shots, folder = generation_inputs(slug)
    manifest = load_manifest(folder / "assets.json", slug)
    entries = {int(k): v for k, v in manifest.get("shots", {}).items()}
    rows = []
    start = 0.0
    for shot in shots:
        entry = entries.get(int(shot["seq"]), {})
        duration = float(shot["duration_sec"] or 0)
        if entry.get("status") == "generated":
            rows.append(
                {
                    "seq": shot["seq"],
                    "start_sec": round(start, 2),
                    "duration_sec": duration,
                    "beat": shot.get("beat", ""),
                    "file": entry.get("file", ""),
                    "generated_sec": entry.get("generated_sec"),
                    "model": entry.get("model_label") or entry.get("model"),
                    "resolution": entry.get("resolution"),
                    "prompt": shot.get("prompt", ""),
                    "description": shot.get("description", ""),
                }
            )
        start += duration
    return rows


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    fields = ["seq", "start_sec", "duration_sec", "beat", "file", "generated_sec", "model", "resolution", "description", "prompt"]
    writer = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()
