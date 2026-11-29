"""The vision power: view_image shows an agent an image from its worktree. Images ride in a user
message after the step's tool results (tool results can't hold images), old ones are dropped
past agents.keep_images, and base64 never reaches the logs. Scripted fake model, no API key.

    uv run python tests/vision.py
"""

from __future__ import annotations

import asyncio
import itertools
import json
import struct
import sys
import tempfile
import zlib
from pathlib import Path

from gek.agent import sniff_image
from gek.config import load_config, write_default_config
from gek.gitrepo import Repo
from gek.logs import RunLog
from gek.swarm import Swarm

_ids = itertools.count()
results: list[tuple[bool, str]] = []


def check(ok: bool, what: str) -> None:
    results.append((bool(ok), what))
    print(f"  {'PASS' if ok else 'FAIL'}  {what}")


def call(_tool: str, **args) -> dict:
    return {"id": f"c{next(_ids)}", "type": "function",
            "function": {"name": _tool, "arguments": json.dumps(args)}}


def tiny_png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\xff")) + chunk(b"IEND", b""))


def images_in(messages) -> list[str]:
    out = []
    for m in messages:
        if isinstance(m.get("content"), list):
            out += [p["image_url"]["url"] for p in m["content"] if p.get("type") == "image_url"]
    return out


def paired(messages) -> bool:
    open_ids: set[str] = set()
    for m in messages:
        if m.get("role") == "assistant":
            open_ids = {tc["id"] for tc in m.get("tool_calls") or []}
        elif m.get("role") == "tool" and m.get("tool_call_id") not in open_ids:
            return False
    return True


async def scenario(tmp: Path, roles: dict, vision_ceiling: bool = True):
    tmp.mkdir(parents=True)
    cfg_path = tmp / "config.json"
    write_default_config(cfg_path, "Test vision.")
    raw = json.loads(cfg_path.read_text())
    raw["orchestrator"].update(min_sleep_s=0.5, debounce_s=0.2, inbox_poll_s=0.3)
    raw["agents"].update(keep_images=2, max_image_bytes=2000, status_every_steps=100)
    raw["ceiling"]["vision"] = vision_ceiling
    cfg_path.write_text(json.dumps(raw, indent=2))
    cfg = load_config(cfg_path)
    await Repo.init(cfg.repo_dir, cfg.raw["goal"], None, None)
    log = RunLog(cfg.logs_dir, echo=False)
    swarm = Swarm(cfg, log)
    seen: dict = {"calls": {}, "tools": {}}

    async def fake(model, messages, tools, actor):
        await asyncio.sleep(0.01)
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        if actor == "orchestrator":
            if not seen.get("spawned"):
                seen["spawned"] = True
                calls = [call("write_role", **spec) for spec in roles.values()]
                calls += [call("spawn", role=name) for name in roles]
                calls.append(call("sleep", seconds=600, reason="wait"))
                return {"role": "assistant", "content": "", "tool_calls": calls}, usage
            alive = [a for a in swarm.agents.values() if a.status in ("starting", "running")]
            name = "halt" if not alive else "sleep"
            args = {"reason": "done"} if not alive else {"seconds": 600, "reason": "w"}
            return {"role": "assistant", "content": "", "tool_calls": [call(name, **args)]}, usage
        seen["tools"][actor] = [t["function"]["name"] for t in tools or []]
        steps = seen["calls"].setdefault(actor, [])
        steps.append(json.loads(json.dumps(messages)))
        n = len(steps)
        if not actor.startswith("looker"):
            return {"role": "assistant", "content": "", "tool_calls": [call("finish", summary="blind")]}, usage
        if n == 1:
            wt = swarm.agents[actor].worktree
            (wt / "img.png").write_bytes(tiny_png())
            (wt / "notes.txt").write_text("not an image")
            (wt / "big.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 3000)
            return {"role": "assistant", "content": "", "tool_calls": [
                call("view_image", path="img.png"), call("view_image", path="notes.txt"),
                call("view_image", path="big.png"), call("view_image", path="../outside.png"),
                call("view_image", path="nope.png")]}, usage
        if n in (2, 3):
            return {"role": "assistant", "content": "", "tool_calls": [call("view_image", path="img.png")]}, usage
        return {"role": "assistant", "content": "", "tool_calls": [call("finish", summary="saw it")]}, usage

    swarm.llm.fake = fake
    await asyncio.wait_for(swarm.run(), timeout=60)
    log.close()
    ev = [json.loads(l) for l in open(log.dir / "events.jsonl")]
    return swarm, seen, ev, log.dir


async def main() -> int:
    check(sniff_image(tiny_png()) == "image/png" and sniff_image(b"RIFF\0\0\0\0WEBPVP8 ") == "image/webp"
          and sniff_image(b"\xff\xd8\xff\xe0") == "image/jpeg" and sniff_image(b"hello") is None,
          "images are sniffed by magic bytes")
    tmp = Path(tempfile.mkdtemp(prefix="gek-vision-"))
    looker = {"name": "looker", "mandate": "look at images", "writes": ["*"], "powers": {"vision": True}}
    blind = {"name": "blind", "mandate": "no eyes", "writes": ["*"]}
    swarm, seen, ev, logdir = await scenario(tmp / "a", {"looker": looker, "blind": blind})
    lid = next((a for a in seen["tools"] if a.startswith("looker")), "")
    bid = next((a for a in seen["tools"] if a.startswith("blind")), "")
    check("view_image" in seen["tools"].get(lid, []), "a role with vision gets view_image")
    check(bid and "view_image" not in seen["tools"][bid], "a role without it doesn't")
    steps = seen["calls"].get(lid, [])
    sysmsg = steps[0][0]["content"] if steps else ""
    check("vision" in sysmsg, "the agent's system prompt lists the power")

    s2 = steps[1] if len(steps) > 1 else []
    tools2 = {m["tool_call_id"]: m["content"] for m in s2 if m.get("role") == "tool"}
    outs = list(tools2.values())
    check(len(outs) == 5 and outs[0].startswith("ok: img.png (image/png"), "view_image reports what it attached")
    check(len(outs) == 5 and "not a PNG" in outs[1], "a non-image is refused")
    check(len(outs) == 5 and "the limit is 2,000" in outs[2], "an oversized image is refused")
    check(len(outs) == 5 and "outside your worktree" in outs[3], "paths outside the worktree are refused")
    check(len(outs) == 5 and outs[4].startswith("ERROR: no file"), "a missing file is an error")
    last = s2[-1] if s2 else {}
    check(last.get("role") == "user" and isinstance(last.get("content"), list)
          and images_in([last]) and images_in([last])[0].startswith("data:image/png;base64,"),
          "the image arrives as a data URL in a user message after the tool results")
    check(all(paired(m) for m in steps), "no tool result is orphaned from its call")
    s4 = steps[3] if len(steps) > 3 else []
    check(len(images_in(s4)) == 2 and any("image dropped" in json.dumps(m) for m in s4),
          "past keep_images, older images are dropped from the history")

    blob = images_in(s2)[0].split(",", 1)[1] if images_in(s2) else "unset"
    texts = [p.read_text(encoding="utf-8") for p in Path(logdir).rglob("*.jsonl")]
    check(texts and not any(blob in t for t in texts), "no base64 in events or transcripts")
    exits = {e["actor"].split("/")[0]: e["data"]["how"] for e in ev if e["kind"] == "agent_exit"}
    check(exits.get("looker") == "finish" and exits.get("blind") == "finish", "both agents finish")

    _, _, ev2, _ = await scenario(tmp / "b", {"looker": looker}, vision_ceiling=False)
    rej = [e for e in ev2 if e["kind"] == "role_rejected"]
    check(rej and "vision" in json.dumps(rej[0]["data"]), "vision above the ceiling is rejected")

    bad = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(bad)}/{len(results)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
