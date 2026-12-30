import type { CompressEntry, CompressRequest, CompressResolution, CompressSource } from "./types";

/** Limits here are decimal, because "16 MB" has to be safe for a service that
 *  means 16,000,000. The app's general bytes() helper divides by 1024 and would
 *  show a file that is exactly at the limit as 15.3 MB. Rounded up, so that a
 *  file over the limit never reads as if it were on it. */
export function decimalSize(bytes: number): string {
  if (bytes >= 1e9) return `${(Math.ceil(bytes / 1e7) / 100).toFixed(2)} GB`;
  if (bytes >= 1e8) return `${Math.ceil(bytes / 1e6)} MB`;
  if (bytes >= 1e6) return `${(Math.ceil(bytes / 1e5) / 10).toFixed(1)} MB`;
  return `${Math.ceil(bytes / 1e3)} KB`;
}

/** "90% smaller", or "" when it is not. Never claims 100%. */
export function percentSmaller(before: number, after: number): string {
  if (before <= 0 || after >= before) return "";
  const percent = Math.min(99, Math.round((1 - after / before) * 100));
  return percent > 0 ? `${percent}% smaller` : "";
}

const CODECS: Record<string, string> = {
  h264: "H.264", hevc: "H.265", av1: "AV1", vp9: "VP9", vp8: "VP8", prores: "ProRes",
  mpeg4: "MPEG-4", mpeg2video: "MPEG-2", aac: "AAC", mp3: "MP3", opus: "Opus",
  ac3: "AC-3", eac3: "E-AC-3", flac: "FLAC", vorbis: "Vorbis",
};
export const codecLabel = (codec: string): string => CODECS[codec] ?? codec.toUpperCase();

export const bitrate = (kbps: number): string =>
  kbps >= 1000 ? `${(kbps / 1000).toFixed(1)} Mbps` : `${Math.round(kbps)} kbps`;

export const frameRate = (fps: number): string =>
  `${Number.isInteger(fps) ? fps : fps.toFixed(2).replace(/\.?0+$/, "")} fps`;

const channels = (count: number): string =>
  count === 1 ? "mono" : count === 2 ? "stereo" : `${count} channels`;

export function describeVideo(source: CompressSource): string {
  return [
    `${source.width} × ${source.height}`,
    codecLabel(source.videoCodec),
    source.videoKbps ? bitrate(source.videoKbps) : "",
    frameRate(source.fps),
  ].filter(Boolean).join(" · ");
}

export function describeAudio(source: CompressSource): string {
  if (!source.audioCodec) return "No sound";
  return [
    codecLabel(source.audioCodec),
    source.sampleRate ? `${source.sampleRate / 1000} kHz` : "",
    source.audioChannels ? channels(source.audioChannels) : "",
    source.audioKbps ? bitrate(source.audioKbps) : "",
  ].filter(Boolean).join(" · ");
}

export const LIMITS = {
  size: { min: 1, max: 10_000, unit: "MB" },
  bitrate: { min: 50, max: 100_000, unit: "kbps" },
} as const;

/** The typed number, or null when it is not one that can be used. */
export function parseAmount(text: string, kind: "size" | "bitrate"): number | null {
  const trimmed = text.trim();
  if (!/^\d+([.,]\d+)?$/.test(trimmed)) return null;
  const value = Number(trimmed.replace(",", "."));
  return value >= LIMITS[kind].min && value <= LIMITS[kind].max ? value : null;
}

/** Identifies the exact choices a plan answers, so a late reply to earlier ones
 *  cannot enable the button for these. */
export const planKey = (request: CompressRequest | null): string =>
  request ? JSON.stringify([request.fileIds, request.target, request.resolution,
    request.codec, request.keepAudio]) : "";

/** How the picture holds up at its own resolution. Deliberately not "like the
 *  original": a clean 360p copy of a 1080p video is not that. */
export const QUALITY = {
  close: "Clean", fair: "Good", soft: "Soft", poor: "Blocky",
} as const;
const WORST_FIRST = ["poor", "soft", "fair", "close"] as const;
export const looksBad = (quality: string): boolean => quality === "soft" || quality === "poor";

export interface ResolutionTile {
  id: string;
  label: string;
  size: string;
  look: string;
  bad: boolean;
}

/** The choices for a batch. With one video each tile has exact dimensions; with
 *  several it says how many of them would look bad. A video already smaller than
 *  a rung keeps its own size, as the engine does. */
export function resolutionTiles(entries: CompressEntry[]): ResolutionTile[] {
  const plans = entries.flatMap((entry) => (entry.plan ? [entry.plan] : []));
  if (!plans.length) return [];
  const rungs = [...new Set(plans.flatMap((p) => p.resolutions.map((r) => r.id)))]
    .filter((id) => id !== "auto" && id !== "source")
    .sort((a, b) => Number(b) - Number(a));
  const ready = plans.filter((p) => p.status === "ready");

  const tiles = ["auto", "source", ...rungs].map((id) => {
    const pick = (p: (typeof plans)[number]): CompressResolution =>
      p.resolutions.find((r) => r.id === id) ?? p.resolutions.find((r) => r.id === "source")!;
    const picks = ready.map(pick);
    const worst = WORST_FIRST.find((q) => picks.some((r) => r.quality === q));
    const count = picks.filter((r) => looksBad(r.quality)).length;
    const one = plans.length === 1 ? pick(plans[0]) : null;
    const slower = one && one.fps < plans[0].source.fps - 0.01 ? ` · ${frameRate(one.fps)}` : "";
    return {
      id,
      label: id === "auto" ? "Auto" : id === "source" ? (one?.label ?? "Original") : `${id}p`,
      size: one ? `${one.width} × ${one.height}${slower}`
        : id === "auto" ? "Best for each video"
          : id === "source" ? "Keep each size" : "At most",
      look: !worst ? ""
        : count && picks.length > 1 ? `${QUALITY[worst]} for ${count} of ${picks.length}`
          : QUALITY[worst],
      bad: count > 0,
    };
  });
  // 240p is a last resort: shown only when the size above it already looks bad.
  // Hidden here and not in the engine, which must still honour it for every file.
  if (tiles.at(-1)!.id === "240" && !tiles.at(-2)!.bad) tiles.pop();
  return tiles;
}
