# -*- coding: utf-8 -*-
"""播放进度门槛：短片/长片写入与续播列表一致。"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _extract(html: str, start: str, end: str) -> str:
    return start + html.split(start, 1)[1].split(end, 1)[0]


class PlayProgressTests(unittest.TestCase):
    def test_progress_helpers_exist_in_template(self) -> None:
        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        for needle in (
            "function playProgressThreshold(",
            "function playProgressNearEnd(",
            "play_progress_saved",
            "play_progress_skipped",
            "below_threshold",
            'source || "unknown"',
        ):
            self.assertIn(needle, html)

    def test_short_clip_saves_and_lists_under_five_seconds(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node unavailable")

        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        helpers = "\n".join(
            [
                _extract(html, "function loadPlayProgressMap(", "function playProgressThreshold("),
                _extract(html, "function playProgressThreshold(", "function playProgressNearEnd("),
                _extract(html, "function playProgressNearEnd(", "function getPlayProgress("),
                _extract(html, "function getPlayProgress(", "function getPlayRow("),
                _extract(html, "function getPlayRow(", "function savePlayProgress("),
                _extract(html, "function savePlayProgress(", "function historyHints("),
                _extract(html, "function historyEntries(", "async function renderContinueBar("),
            ]
        )
        script = textwrap.dedent(
            r"""
            const checks = [];
            function check(cond, label) { if (!cond) throw new Error(label); checks.push(label); }
            let storage = "{}";
            const logs = [];
            const PLAY_PROG_KEY = "vg_play_progress";
            const state = { root: "C:\\" };
            const localStorage = {
              getItem(key) { return key === PLAY_PROG_KEY ? storage : null; },
              setItem(key, value) { if (key !== PLAY_PROG_KEY) throw new Error(key); storage = value; },
            };
            function clientLog(event, fields, level) { logs.push({ event, fields, level }); }
            function renderContinueBar() {}
            """
        ) + helpers + textwrap.dedent(
            r"""
            // 15s 短片播到 2.5s：旧逻辑 t<5 直接丢；新逻辑应写入并可续播。
            savePlayProgress("short", 2.5, 15.2, { name: "短片", root: "C:\\", rel: "a.mp4" }, "close");
            const map1 = loadPlayProgressMap();
            check(!!map1.short, "short_saved");
            check(map1.short.t >= 2.5, "short_time_kept");
            check(historyEntries("resume").some((r) => r.id === "short"), "short_in_resume");
            check(logs.some((l) => l.event === "play_progress_saved"), "short_saved_log");

            // 15s 短片只看 0.8s：仍应跳过并打 skipped 日志。
            storage = "{}";
            logs.length = 0;
            savePlayProgress("short2", 0.8, 15.2, { name: "短片2" }, "close");
            check(!loadPlayProgressMap().short2, "too_brief_not_saved");
            check(logs.some((l) => l.event === "play_progress_skipped" && l.fields.reason === "below_threshold"), "too_brief_skipped_log");

            // 长片 4.4s：仍低于 5s 门槛。
            storage = "{}";
            logs.length = 0;
            savePlayProgress("long", 4.4, 600, { name: "长片" }, "close");
            check(!loadPlayProgressMap().long, "long_below_threshold");

            // 长片 5.2s：写入后 resume 必须能看见。
            storage = "{}";
            logs.length = 0;
            savePlayProgress("long2", 5.2, 600, { name: "长片2" }, "close");
            const row = loadPlayProgressMap().long2;
            check(!!row && row.t >= 5, "long_saved");
            check(historyEntries("resume").some((r) => r.id === "long2"), "long_in_resume");
            check(getPlayProgress("long2") >= 5, "long_resume_seek");

            // 短片接近片尾应记 done。
            storage = "{}";
            savePlayProgress("done1", 14.2, 15.0, { name: "看完" }, "close");
            check(loadPlayProgressMap().done1.done === true, "short_near_end_done");
            check(historyEntries("done").some((r) => r.id === "done1"), "done_tab");
            check(!historyEntries("resume").some((r) => r.id === "done1"), "done_not_resume");

            console.log(JSON.stringify({ ok: true, checks }));
            """
        )

        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            cwd=str(ROOT),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(payload["ok"])
        self.assertIn("short_saved", payload["checks"])


if __name__ == "__main__":
    unittest.main()
