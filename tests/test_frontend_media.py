"""Run the gallery's inline media helpers in Node with an offline player and fake CDN."""
from __future__ import annotations

import shutil
import subprocess
import unittest

from tests.index_html_js import extract_index_js, read_index_html


@unittest.skipUnless(shutil.which("node"), "node unavailable")
class FrontendMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = read_index_html()

    def run_js(self, names, script):
        helpers = extract_index_js(self.page, *names)
        result = subprocess.run(
            ["node"], input='const assert = require("node:assert/strict");\n' + helpers
            + "\n(async () => {\n" + script + '\nconsole.log("ok");\n})();',
            encoding="utf-8", capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_hls_retry_switch_and_resume(self):
        self.assertNotIn('<script src="https://cdn.jsdelivr.net/npm/hls.js', self.page)
        self.run_js([
            "hlsPlayer",
            "hlsLoadPromise",
            "hlsRequestSeq",
            "currentPlayId",
            "mediaErrorFields",
            "setPlayerCurrentTime",
            "destroyHls",
            "ensureHlsLoaded",
            "playHls",
            "formatResumeTime",
            "resumePlayback",
        ], r"""
globalThis.window = {};
globalThis.clientLog = () => {};
globalThis.currentPlayId = "last";
globalThis.currentOperationId = "";
globalThis.playerDiag = null;
const scripts = [], attached = [], timers = new Set();
globalThis.document = {
  createElement() { return {remove() { this.removed = true; }}; },
  head: {appendChild(script) { scripts.push(script); }},
};
globalThis.setTimeout = fn => { timers.add(fn); return fn; };
globalThis.clearTimeout = fn => timers.delete(fn);
const video = {
  isConnected: true, canPlayType: () => "maybe", play: async () => {},
  hasAttribute: key => key in video, removeAttribute: key => delete video[key],
  pause() {}, load() { video.currentTime = 0; video.readyState = 0; },
};
const info = {textContent: ""};
globalThis.$ = key => key === "player" ? video : info;
globalThis.getPlayProgress = id => id === "last" ? 50 : 0;
let failures = 0;
const failed = () => ++failures;
await playHls("native");
assert.equal(video.src, "native");
assert.equal(scripts.length, 0);
video.canPlayType = () => "";
video.readyState = 1;
video.currentTime = 130;
let attempt = playHls("timeout", failed);
assert.equal(video.currentTime, 0);
for (const timer of timers) timer();
await attempt;
assert.equal(failures, 1);
assert.equal(scripts[0].removed, true);
attempt = playHls("error", failed);
scripts[1].onerror();
await attempt;
assert.equal(failures, 2);
const old = playHls("old", failed);
resumePlayback(video, "last");
destroyHls();
const current = playHls("current", failed);
resumePlayback(video, "new");
assert.equal(video.onloadedmetadata, null);
assert.equal(scripts.length, 3);
window.Hls = class {
  static isSupported() { return true; }
  static Events = {MANIFEST_PARSED: "ready", ERROR: "error"};
  loadSource(url) { this.url = url; }
  attachMedia() { attached.push(this.url); }
  on() {} destroy() {}
};
scripts[2].onload();
await Promise.all([old, current]);
assert.deepEqual(attached, ["current"]);
assert.equal(timers.size, 0);
resumePlayback(video, "last");
video.duration = 90;
video.onloadedmetadata();
assert.equal(video.currentTime, 50);
assert.equal(video.onloadedmetadata, null);
destroyHls();
delete window.Hls;
document.createElement = () => { throw Error("blocked"); };
attempt = playHls("closed", failed);
destroyHls();
await attempt;
assert.equal(failures, 2);
""")

    def test_thumb_lru_releases_after_pending_consumers(self):
        self.run_js([
            "THUMB_CACHE_LIMIT",
            "thumbObjectUrls",
            "rememberThumbObjectUrl",
            "forgetThumbObjectUrl",
            "displayThumbObjectUrl",
            "applyCachedThumb",
        ], r"""
const revoked = [];
URL.revokeObjectURL = src => revoked.push(src);
const img = key => Object.assign(new EventTarget(), {dataset: {thumbUrl: key}, style: {}});
for (let i = 0; i < THUMB_CACHE_LIMIT; i++) rememberThumbObjectUrl(String(i), "blob:" + i);
const visible = img("0"), first = img("1"), second = img("1");
assert.ok(applyCachedThumb(visible));
visible.dispatchEvent(new Event("load"));
assert.ok(applyCachedThumb(first));
assert.ok(applyCachedThumb(second));
rememberThumbObjectUrl("next", "blob:next");
assert.deepEqual(revoked, ["blob:2"]);
assert.equal(applyCachedThumb(img("2")), false);
for (let i = 0; i < THUMB_CACHE_LIMIT; i++) rememberThumbObjectUrl("new" + i, "blob:new" + i);
assert.equal(thumbObjectUrls.size, THUMB_CACHE_LIMIT);
assert.equal(visible.src, "blob:0");
assert.ok(revoked.includes(visible.src));
first.dispatchEvent(new Event("load"));
assert.ok(!revoked.includes("blob:1"));
rememberThumbObjectUrl("1", "blob:replacement");
second.dispatchEvent(new Event("error"));
second.dispatchEvent(new Event("load"));
assert.equal(revoked.filter(src => src === "blob:1").length, 1);
assert.ok(!revoked.includes("blob:replacement"));
assert.equal(thumbObjectUrls.get("1").src, "blob:replacement");
""")

    def test_manual_cover_replacement_during_shared_download(self):
        self.run_js([
            "THUMB_PENDING_SRC",
            "THUMB_CONCURRENCY",
            "THUMB_CACHE_LIMIT",
            "thumbObjectUrls",
            "thumbRequests",
            "thumbWait",
            "thumbBusy",
            "thumbIdFromUrl",
            "thumbPermanentlyFailed",
            "clearThumbGaveUp",
            "rememberThumbObjectUrl",
            "forgetThumbObjectUrl",
            "displayThumbObjectUrl",
            "applyThumbGaveUpDom",
            "applyCachedThumb",
            "thumbUrlFor",
            "queueThumb",
            "pumpThumbs",
            "fetchThumbBlob",
            "startThumb",
            "thumbLoadReady",
            "thumbLoadGiveUp",
            "thumbLoadFailed",
            "logThumbDiag",
            "requestThumbReload",
            "applyCoverLocally",
        ], r"""
const pending = [];
globalThis.fetch = (url, opts) => {
  assert.equal(opts.cache, "no-store");
  return new Promise(resolve => pending.push(blob => resolve({
    ok: true, headers: new Map([["content-type", "image/jpeg"]]), blob: async () => blob,
  })));
};
globalThis.THUMB_CONCURRENCY = 8;
globalThis.THUMB_PENDING_SRC = "pending";
globalThis.state = {loadedVideos: []};
globalThis.$ = () => null;
globalThis.clientLog = globalThis.clearThumbGaveUp = () => {};
globalThis.thumbPermanentlyFailed = () => false;
URL.createObjectURL = blob => "blob:" + blob;
const url = thumbUrlFor("id", 123, "D");
const image = () => Object.assign(new EventTarget(), {
  dataset: {thumbUrl: url}, isConnected: true, style: {}, closest: () => null,
});
const grid = image(), history = image();
const card = {dataset: {id: "id"}, querySelector: () => grid};
globalThis.document = {querySelectorAll: selector => selector === "#grid .card" ? [card] : []};
queueThumb(grid);
queueThumb(history);
assert.equal(pending.length, 1);
applyCoverLocally("id", {thumb_v: 123}, "D");
assert.equal(pending.length, 2);
pending[0]("old");
await new Promise(setImmediate);
assert.equal(thumbObjectUrls.has(url), false);
assert.equal(thumbRequests.size, 1);
pending[1]("new");
await new Promise(setImmediate);
assert.equal(pending.length, 2);
assert.equal(grid.src, "blob:new");
assert.equal(history.src, "blob:new");
assert.equal(thumbObjectUrls.get(url).src, "blob:new");
""")

    def test_thumb_requests_share_only_in_flight(self):
        self.run_js([
            "thumbRequests",
            "fetchThumbBlob",
        ], r"""
const url = "/thumb/id?v=0&defer=1&root=D";
const requests = [];
let pending = true;
globalThis.fetch = async (key, opts) => {
  assert.equal(opts.cache, "no-store");
  requests.push(key);
  const headers = new Map(pending ? [["X-VG-Thumb-Status", "pending"]] : [["content-type", "image/jpeg"]]);
  return {ok: !pending, status: pending ? 503 : 200, headers, blob: async () => "jpeg"};
};
const first = fetchThumbBlob(url);
assert.equal(first, fetchThumbBlob(url));
await assert.rejects(first, error => error.temporary);
assert.equal(thumbRequests.size, 0);
pending = false;
const retry = fetchThumbBlob(url);
assert.equal(retry, fetchThumbBlob(url));
const other = fetchThumbBlob(url.replace("root=D", "root=E"));
assert.equal(await retry, "jpeg");
assert.equal(await other, "jpeg");
assert.equal(requests.length, 3);
assert.equal(thumbRequests.size, 0);
assert.equal(await fetchThumbBlob(url), "jpeg");
assert.equal(requests.length, 4);
""")
