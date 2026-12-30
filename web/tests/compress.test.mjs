import test from "node:test";
import assert from "node:assert/strict";
import {
  codecLabel, decimalSize, describeAudio, frameRate, parseAmount, percentSmaller, planKey,
  resolutionTiles,
} from "../lib/compress.ts";

test("sizes are decimal and never round an overshoot down to the limit", () => {
  assert.equal(decimalSize(16_000_000), "16.0 MB");
  assert.equal(decimalSize(16_000_001), "16.1 MB");
  assert.equal(decimalSize(100_000_000), "100 MB");
  assert.equal(decimalSize(100_000_001), "101 MB");
  assert.equal(decimalSize(999_999), "1000 KB");
  assert.equal(decimalSize(1_500_000_000), "1.50 GB");
});

test("percent smaller is honest at both ends", () => {
  assert.equal(percentSmaller(100, 10), "90% smaller");
  assert.equal(percentSmaller(100, 100), "");
  assert.equal(percentSmaller(100, 120), "");
  assert.equal(percentSmaller(1_000_000, 1), "99% smaller");
});

test("labels read the way people write them", () => {
  assert.equal(codecLabel("hevc"), "H.265");
  assert.equal(codecLabel("xyz"), "XYZ");
  assert.equal(frameRate(29.97), "29.97 fps");
  assert.equal(frameRate(30), "30 fps");
  assert.equal(describeAudio({ audioCodec: null }), "No sound");
  assert.equal(describeAudio({ audioCodec: "aac", sampleRate: 48000, audioChannels: 2,
    audioKbps: 195 }), "AAC · 48 kHz · stereo · 195 kbps");
});

test("typed amounts are accepted only when usable", () => {
  assert.equal(parseAmount(" 7.5 ", "size"), 7.5);
  assert.equal(parseAmount("7,5", "size"), 7.5);
  for (const bad of ["", "0", "-1", "abc", "1e3", "10001"]) {
    assert.equal(parseAmount(bad, "size"), null, bad);
  }
  assert.equal(parseAmount("49", "bitrate"), null);
  assert.equal(parseAmount("50", "bitrate"), 50);
});

test("a plan only matches the choices it was made for", () => {
  const request = { fileIds: ["a"], target: { kind: "size", megabytes: 16 },
    resolution: "auto", codec: "h264", keepAudio: true };
  assert.equal(planKey(request), planKey({ ...request }));
  assert.notEqual(planKey(request), planKey({ ...request, fileIds: ["a", "b"] }));
  assert.notEqual(planKey(request), planKey({ ...request, keepAudio: false }));
  assert.equal(planKey(null), "");
});

const rung = (id, quality, fps = 30) =>
  ({ id, label: id === "source" ? "Original (1080p)" : id, width: 10, height: 20, fps, quality });
const entry = (resolutions, status = "ready") =>
  ({ fileId: "x", error: null, plan: { status, source: { fps: 60 }, resolutions } });

test("one video gets exact sizes, a batch gets counts", () => {
  const big = entry([rung("auto", "fair"), rung("source", "poor"), rung("720", "fair")]);
  const small = entry([rung("auto", "fair"), rung("source", "fair")]);
  const single = resolutionTiles([big]);
  assert.deepEqual(single.map((t) => t.id), ["auto", "source", "720"]);
  assert.equal(single[1].size, "10 × 20 · 30 fps");
  assert.equal(single[1].look, "Blocky");
  const batch = resolutionTiles([big, small]);
  assert.equal(batch[1].look, "Blocky for 1 of 2");
  assert.equal(batch[2].look, "Good"); // the small one keeps its own size
  assert.equal(resolutionTiles([entry([rung("auto", "fair"), rung("source", "fair")],
    "already_fits")])[0].look, "");
  assert.deepEqual(resolutionTiles([]), []);
});

test("240p is offered only when the next size up looks bad", () => {
  const ids = (quality) => resolutionTiles([entry([rung("auto", "fair"), rung("source", "poor"),
    rung("360", quality), rung("240", "fair")])]).map((t) => t.id);
  assert.deepEqual(ids("fair"), ["auto", "source", "360"]);
  assert.deepEqual(ids("soft"), ["auto", "source", "360", "240"]);
});
