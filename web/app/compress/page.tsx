"use client";

/* Compress: make videos small enough to send.
 *
 * Its own screen because the question is different. Convert asks what a file
 * should become; this asks how small it has to be, and the format is incidental.
 *
 * One set of choices covers the whole list, and each result appears on the row of
 * the video it came from, so there is no second list to match up against the first.
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";

import { OutputPreview } from "@/components/OutputPreview";
import {
  Bar, Button, Check, ErrorBlock, Icons, NoticeList, Segmented, Spinner, TextInput,
} from "@/components/ui";
import { ApiError, api, engineUrl, watchJob } from "@/lib/api";
import {
  LIMITS, QUALITY, decimalSize, describeAudio, describeVideo, looksBad, parseAmount,
  percentSmaller, planKey, resolutionTiles,
} from "@/lib/compress";
import { isDesktop, reveal } from "@/lib/desktop";
import { clock } from "@/lib/format";
import type {
  CompressEntry, CompressOverview, CompressRequest, EngineError, InputFile, Job, JobItem,
  OutputFile,
} from "@/lib/types";

const STORE = "convertor-compress";

interface Choices {
  target: string;
  customKind: "size" | "bitrate";
  customText: string;
  resolution: string;
  codec: "h264" | "h265";
  keepAudio: boolean;
}

const DEFAULTS: Choices = {
  target: "whatsapp", customKind: "size", customText: "", resolution: "auto",
  codec: "h264", keepAudio: true,
};

const asError = (error: unknown): EngineError =>
  error instanceof ApiError ? error.info : {
    code: "unexpected", title: "Something went wrong", detail: String(error), suggestions: [],
  };

const isActive = (job: Job | null) => job?.status === "queued" || job?.status === "running";

function Tile({ selected, onClick, disabled, title, children }: {
  selected: boolean; onClick: () => void; disabled?: boolean; title: string; children: ReactNode;
}) {
  return (
    <button type="button" className="choice" aria-pressed={selected} disabled={disabled}
      onClick={onClick}>
      <span className="t-small t-strong">{title}</span>
      {children}
    </button>
  );
}

/** The one video, playable, so it is clear which file this is. */
function Player({ file }: { file: InputFile }) {
  const [failed, setFailed] = useState(false);
  return (
    <div className="flex h-[200px] w-full shrink-0 items-center justify-center bg-black sm:w-[280px]">
      {failed ? (
        <p className="px-4 text-center t-small text-[#9a9aa3]">No preview for this format</p>
      ) : (
        <video controls playsInline preload="metadata" className="h-full w-full object-contain"
          src={engineUrl(`/api/files/${file.id}/raw`)} aria-label={file.name}
          onError={() => setFailed(true)} />
      )}
    </div>
  );
}

function Outcome({ item, before, limit, onPreview }: {
  item: JobItem; before: number; limit: number | null; onPreview: (output: OutputFile) => void;
}) {
  const [revealFailed, setRevealFailed] = useState(false);
  const output = item.outputs[0];

  if (item.status === "queued" || item.status === "running") {
    return (
      <div className="mt-2">
        <Bar value={item.progress} />
        <p className="mt-1 flex justify-between gap-3 t-micro text-[var(--ink-muted)]">
          <span>{item.status === "queued" ? "Waiting for its turn" : item.message}</span>
          <span className="num">{Math.floor(item.progress * 100)}%</span>
        </p>
      </div>
    );
  }
  if (item.status === "cancelled") {
    return <p className="mt-1 t-small text-[var(--ink-muted)]">Cancelled. The original is untouched.</p>;
  }
  if (item.error) return <div className="mt-2"><ErrorBlock error={item.error} /></div>;
  if (!output) return null;

  const fits = limit === null || output.size <= limit;
  return (
    <div className="mt-2">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <p className="num t-small t-strong" style={{ color: fits ? "var(--ok)" : "var(--warn)" }}>
          {decimalSize(before)} → {decimalSize(output.size)}
          {percentSmaller(before, output.size) && `, ${percentSmaller(before, output.size)}`}
          {limit !== null && (fits ? `. Under ${decimalSize(limit)}` : `. Over ${decimalSize(limit)}`)}
        </p>
        <span className="flex gap-1.5">
          <Button size="sm" onClick={() => onPreview(output)}>Preview</Button>
          {isDesktop() ? (
            <Button size="sm" onClick={async () => setRevealFailed(!(await reveal(output.path)))}>
              Show in folder
            </Button>
          ) : (
            <a className="btn btn-default btn-sm" download={output.name}
              href={api.outputUrl(output.path, true)}>Download</a>
          )}
        </span>
      </div>
      {revealFailed && (
        <p role="alert" className="mt-1 break-all t-micro text-[var(--fail)]">
          The folder could not be opened. The file is at {output.path}
        </p>
      )}
      {item.warnings.length > 0 && (
        <div className="mt-2 px-3"><NoticeList notices={item.warnings} /></div>
      )}
    </div>
  );
}

export default function CompressPage() {
  const [overview, setOverview] = useState<CompressOverview | null>(null);
  const [workspace, setWorkspace] = useState<InputFile[]>([]);
  const [files, setFiles] = useState<InputFile[]>([]);
  const [choices, setChoices] = useState<Choices>(DEFAULTS);
  const [plans, setPlans] = useState<{ key: string; entries: CompressEntry[] } | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState<EngineError | null>(null);
  const [planError, setPlanError] = useState<EngineError | null>(null);
  const [uploading, setUploading] = useState(false);
  const [dragging, setDragging] = useState(false);
  const [starting, setStarting] = useState(false);
  const [preview, setPreview] = useState<OutputFile | null>(null);
  const [restored, setRestored] = useState(false);

  const picker = useRef<HTMLInputElement>(null);
  const stopWatching = useRef<(() => void) | null>(null);
  const launching = useRef(false);

  const change = (next: Partial<Choices>) => setChoices((now) => ({ ...now, ...next }));

  /* ------------------------------------------------- leaving and coming back */

  const follow = useCallback((next: Job) => {
    stopWatching.current?.();
    setJob(next);
    stopWatching.current = isActive(next) ? watchJob(next.id, setJob, setJob) : null;
  }, []);

  useEffect(() => {
    let gone = false;
    let saved: { fileIds?: string[]; jobId?: string; choices?: Partial<Choices> } = {};
    try {
      saved = JSON.parse(sessionStorage.getItem(STORE) ?? "{}");
    } catch { /* unreadable or unavailable: start fresh */ }

    api.compression().then((data) => !gone && setOverview(data))
      .catch((e) => !gone && setError(asError(e)));
    (async () => {
      const listed = await api.listFiles().catch(() => ({ files: [] as InputFile[] }));
      const running = saved.jobId ? await api.job(saved.jobId).catch(() => null) : null;
      if (gone) return;
      const videos = listed.files.filter((file) => file.category === "video");
      setWorkspace(videos);
      setFiles(videos.filter((file) => saved.fileIds?.includes(file.id)));
      if (saved.choices) setChoices({ ...DEFAULTS, ...saved.choices });
      if (running) follow(running);
      setRestored(true);
    })();
    return () => {
      gone = true;
      stopWatching.current?.();
    };
  }, [follow]);

  useEffect(() => {
    if (!restored) return;
    try {
      sessionStorage.setItem(STORE, JSON.stringify({
        fileIds: files.map((file) => file.id), jobId: job?.id, choices,
      }));
    } catch { /* private windows may refuse; nothing depends on it */ }
  }, [restored, files, job?.id, choices]);

  /* ------------------------------------------------------------------- files */

  const running = isActive(job);
  const locked = running || starting;

  const add = useCallback(async (chosen: File[]) => {
    if (!chosen.length) return;
    setError(null);
    // An empty type means the browser does not know, as with MKV. The engine will.
    const videos = chosen.filter((file) => !file.type || file.type.startsWith("video/"));
    const refused = chosen.filter((file) => !videos.includes(file)).map((file) => file.name);
    setUploading(true);
    try {
      if (videos.length) {
        const result = await api.upload(videos);
        const good = result.files.filter((file) => file.category === "video");
        for (const file of result.files) {
          if (good.includes(file)) continue;
          refused.push(file.name);
          // It was copied in a moment ago only to find out what it was.
          api.removeFile(file.id).catch(() => null);
        }
        setFiles((now) => [...now, ...good]);
        if (result.rejected.length) setError(result.rejected[0].error);
      }
      if (refused.length) {
        setError({
          code: "not_video",
          title: refused.length === 1 ? `${refused[0]} is not a video`
            : `${refused.length} files are not videos`,
          detail: "Only videos can be compressed here.",
          suggestions: ["Images, audio and documents can be made smaller on Convert."],
        });
      }
    } catch (e) {
      setError(asError(e));
    } finally {
      setUploading(false);
    }
  }, []);

  /* -------------------------------------------------------------------- plan */

  const preset = overview?.targets.find((target) => target.id === choices.target);
  const amount = parseAmount(choices.customText, choices.customKind);
  const request = useMemo<CompressRequest | null>(() => {
    if (!files.length) return null;
    const target = preset ? { kind: "size" as const, megabytes: preset.megabytes }
      : choices.target !== "custom" || amount === null ? null
        : choices.customKind === "size" ? { kind: "size" as const, megabytes: amount }
          : { kind: "bitrate" as const, videoKbps: amount };
    return target && {
      fileIds: files.map((file) => file.id), target, resolution: choices.resolution,
      codec: choices.codec, keepAudio: choices.keepAudio,
    };
  }, [files, preset, amount, choices]);
  const key = planKey(request);

  useEffect(() => {
    if (!request) return;
    let stale = false;
    const timer = setTimeout(async () => {
      try {
        const { files: entries } = await api.planCompression(request);
        if (stale) return;
        setPlans({ key, entries });
        setPlanError(null);
      } catch (e) {
        if (!stale) setPlanError(asError(e));
      }
    }, 150);
    return () => {
      stale = true;
      clearTimeout(timer);
    };
    // The key is the request; depending on the object would repeat identical calls.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  // The previous answer stays up while the next one loads, minus removed files.
  const entries = (plans?.entries ?? []).filter((e) => files.some((f) => f.id === e.fileId));
  const current = !!key && plans?.key === key && !planError;
  const tiles = resolutionTiles(entries);
  const ready = entries.filter((entry) => entry.plan?.status === "ready");
  const fitting = entries.filter((entry) => entry.plan?.status === "already_fits");
  const tooLong = entries.filter((entry) => entry.plan?.status === "impossible");
  const enough = Math.max(0, ...tooLong.map((entry) => entry.plan!.smallestMegabytes ?? 0));
  const single = files.length === 1 ? entries[0] : undefined;
  const hasSound = entries.some((entry) => entry.plan?.source.audioCodec);
  const autoIsBetter = choices.resolution !== "auto" && ready.some(({ plan }) =>
    looksBad(plan!.selected.quality) &&
    plan!.resolutions[0].width < plan!.selected.width);

  useEffect(() => {
    if (current && tiles.length && !tiles.some((tile) => tile.id === choices.resolution)) {
      change({ resolution: "auto" });
    }
  }, [current, tiles, choices.resolution]);

  /* --------------------------------------------------------------------- run */

  const canStart = current && ready.length > 0 && !locked && !uploading && !!overview?.available;

  const start = useCallback(async () => {
    // The ref closes the gap before React re-renders, where a second press lands.
    if (!canStart || !request || launching.current) return;
    launching.current = true;
    setStarting(true);
    setError(null);
    try {
      follow(await api.startCompression(request));
    } catch (e) {
      setError(asError(e));
    } finally {
      launching.current = false;
      setStarting(false);
    }
  }, [canStart, request, follow]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key === "Enter" && !preview) {
        event.preventDefault();
        start();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [start, preview]);

  const jobTarget = job?.options.target as { megabytes?: number } | undefined;
  const jobLimit = jobTarget?.megabytes ? Math.floor(jobTarget.megabytes * 1e6) : null;
  const finished = job && !running ? job.items.filter((item) => item.outputs.length) : [];

  const total = (pick: (entry: CompressEntry) => number) =>
    ready.reduce((sum, entry) => sum + pick(entry), 0);
  const before = total((entry) => entry.plan!.source.size);
  const after = total((entry) => entry.plan!.estimatedBytes);
  const saving = percentSmaller(before, after);

  return (
    <div className="mx-auto w-full max-w-[820px] px-4 py-8"
      onDragOver={(event) => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        setDragging(true);
      }}
      onDragLeave={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragging(false);
      }}
      onDrop={(event) => {
        event.preventDefault();
        setDragging(false);
        if (!locked && !uploading) add(Array.from(event.dataTransfer.files));
      }}>
      <input ref={picker} type="file" accept="video/*,.mkv" multiple hidden
        onChange={(event) => {
          add(Array.from(event.target.files ?? []));
          event.target.value = "";
        }} />

      <header className="mb-5">
        <h1 className="t-title">Compress video</h1>
        <p className="mt-1 t-small text-[var(--ink-muted)]">
          Makes videos small enough to send. Everything happens on this machine.
        </p>
      </header>

      {overview && !overview.available && (
        <div className="mb-5" role="alert">
          <ErrorBlock error={{ code: "unavailable", title: "Compression is not available",
            detail: overview.reason, suggestions: [] }} />
        </div>
      )}
      {error && (
        <div className="mb-5" role="alert">
          <ErrorBlock error={error} onDismiss={() => setError(null)} />
        </div>
      )}

      {files.length === 0 ? (
        <div className="pane p-4">
          <div className="flex flex-col items-center gap-3 border border-dashed px-4 py-10 text-center"
            style={{ borderColor: dragging ? "var(--select)" : "var(--line-strong)" }}>
            <p className="t-small text-[var(--ink-muted)]">
              Drop one or more videos here. They share the same settings.
            </p>
            <Button variant="primary" disabled={uploading || !restored}
              onClick={() => picker.current?.click()}>
              {uploading ? <><Spinner /> Adding…</> : "Choose videos"}
            </Button>
          </div>
          {workspace.length > 0 && (
            <div className="mt-4">
              <h2 className="t-label mb-1">Already in your workspace</h2>
              <ul>
                {workspace.map((file) => (
                  <li key={file.id} className="flex items-center gap-3 border-b border-[var(--line)] py-1.5">
                    <span className="min-w-0 flex-1 truncate t-small" title={file.name}>{file.name}</span>
                    <span className="num t-micro text-[var(--ink-muted)]">{decimalSize(file.size)}</span>
                    <Button size="sm" aria-label={`Use ${file.name}`}
                      onClick={() => setFiles((now) => [...now, file])}>Use</Button>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      ) : (
        <>
          <section className="pane" aria-label="Videos"
            style={dragging ? { borderColor: "var(--select)" } : undefined}>
            <header className="pane-head">
              <h2 className="t-label">{files.length === 1 ? "Video" : `${files.length} videos`}</h2>
              <Button size="sm" className="ml-auto" disabled={locked || uploading}
                onClick={() => picker.current?.click()}>
                {uploading ? <><Spinner /> Adding…</> : "Add videos"}
              </Button>
            </header>
            <ul>
              {files.map((file) => {
                const entry = entries.find((e) => e.fileId === file.id);
                const plan = entry?.plan;
                const item = job?.items.find((i) => i.inputIds.includes(file.id));
                return (
                  <li key={file.id}
                    className="flex flex-col gap-3 border-b border-[var(--line)] p-3 last:border-b-0 sm:flex-row">
                    {files.length === 1 && <Player key={file.id} file={file} />}
                    <div className="min-w-0 flex-1">
                      <div className="flex items-start gap-2">
                        <p className="min-w-0 flex-1 truncate t-strong" title={file.name}>{file.name}</p>
                        <Button size="sm" variant="quiet" disabled={locked}
                          aria-label={`Take ${file.name} off this list`}
                          onClick={() => setFiles((now) => now.filter((f) => f.id !== file.id))}>
                          <Icons.close className="h-3 w-3" />
                        </Button>
                      </div>
                      <p className="num t-small text-[var(--ink-muted)]">
                        {decimalSize(file.size)}
                        {plan && ` · ${clock(plan.source.duration)} · ${describeVideo(plan.source)}`}
                      </p>
                      {plan && files.length === 1 && (
                        <p className="num t-small text-[var(--ink-muted)]">{describeAudio(plan.source)}</p>
                      )}
                      {entry?.error && (
                        <p className="t-small text-[var(--fail)]">{entry.error.title}. It will be left out.</p>
                      )}
                      {plan && files.length > 1 && !running && (
                        <p className="num t-small text-[var(--ink-muted)]">
                          {plan.status === "already_fits" ? "Already small enough, so it will be left alone"
                            : plan.status === "impossible"
                              ? `Too long for this size. It needs at least ${plan.smallestMegabytes} MB`
                              : <>About {decimalSize(plan.estimatedBytes)} at {plan.selected.width} × {plan.selected.height}
                                {" · "}
                                <span className={looksBad(plan.selected.quality) ? "text-[var(--warn)]" : ""}>
                                  {QUALITY[plan.selected.quality]}
                                </span></>}
                        </p>
                      )}
                      {item && <Outcome item={item} before={file.size} limit={jobLimit} onPreview={setPreview} />}
                    </div>
                  </li>
                );
              })}
            </ul>
          </section>

          <fieldset disabled={locked} className="mt-5 space-y-5">
            <div role="group" aria-labelledby="fit-label">
              <h2 id="fit-label" className="t-label mb-2">
                {files.length > 1 ? "Fit each one under" : "Fit under"}
              </h2>
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
                {overview?.targets.map((target) => (
                  <Tile key={target.id} title={target.label} selected={choices.target === target.id}
                    onClick={() => change({ target: target.id })}>
                    <span className="num t-micro text-[var(--ink-muted)]">{target.detail}</span>
                  </Tile>
                ))}
                <Tile title="Custom" selected={choices.target === "custom"}
                  onClick={() => change({ target: "custom" })}>
                  <span className="t-micro text-[var(--ink-muted)]">Size or bitrate</span>
                </Tile>
              </div>
              {preset?.note && (
                <p className="mt-2 t-small text-[var(--ink-muted)]">{preset.note}</p>
              )}
              {choices.target === "custom" && (
                <div className="mt-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <Segmented ariaLabel="Aim for" value={choices.customKind}
                      onChange={(customKind) => change({ customKind, customText: "" })}
                      options={[{ value: "size", label: "Size" }, { value: "bitrate", label: "Bitrate" }]} />
                    <label htmlFor="custom-amount" className="sr-only">
                      {choices.customKind === "size" ? "Largest size in MB" : "Video bitrate in kbps"}
                    </label>
                    <span className="w-28">
                      <TextInput id="custom-amount" value={choices.customText} disabled={locked}
                        placeholder={choices.customKind === "size" ? "50" : "2000"}
                        onChange={(customText) => change({ customText })} />
                    </span>
                    <span className="t-small text-[var(--ink-muted)]">{LIMITS[choices.customKind].unit}</span>
                  </div>
                  {amount === null && (
                    <p className="mt-1 t-small text-[var(--ink-muted)]">
                      Enter a number from {LIMITS[choices.customKind].min} to{" "}
                      {LIMITS[choices.customKind].max.toLocaleString("en")}.
                    </p>
                  )}
                </div>
              )}
            </div>

            {tiles.length > 0 && (
              <div role="group" aria-labelledby="resolution-label">
                <h2 id="resolution-label" className="t-label mb-2">Resolution</h2>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
                  {tiles.map((tile) => (
                    <Tile key={tile.id} title={tile.label} selected={choices.resolution === tile.id}
                      onClick={() => change({ resolution: tile.id })}>
                      <span className="num t-micro text-[var(--ink-muted)]">{tile.size}</span>
                      {tile.look && (
                        <span className={`t-micro ${tile.bad ? "text-[var(--warn)]" : "text-[var(--ink-muted)]"}`}>
                          {tile.look}
                        </span>
                      )}
                    </Tile>
                  ))}
                </div>
              </div>
            )}

            <div role="group" aria-labelledby="codec-label">
              <h2 id="codec-label" className="t-label mb-2">Codec</h2>
              <div className="grid gap-2 sm:grid-cols-2">
                {overview?.codecs.map((codec) => (
                  <Tile key={codec.id} title={codec.label} selected={choices.codec === codec.id}
                    disabled={!codec.available} onClick={() => change({ codec: codec.id })}>
                    <span className="t-micro text-[var(--ink-muted)]">
                      {codec.available ? codec.detail : "Not in this copy of FFmpeg"}
                    </span>
                  </Tile>
                ))}
              </div>
              {hasSound && (
                <div className="mt-3">
                  <Check checked={choices.keepAudio} label="Keep sound"
                    onChange={(keepAudio) => change({ keepAudio })}
                    help="Turning it off leaves more room for the picture." />
                </div>
              )}
            </div>
          </fieldset>

          <section className="mt-5 border-t border-[var(--line)] pt-4">
            <div aria-live="polite" className="num space-y-1 t-small">
              {ready.length === 1 && files.length === 1 && (
                <p>
                  About {decimalSize(after)} at {ready[0].plan!.selected.width} × {ready[0].plan!.selected.height},
                  from {decimalSize(before)}{saving && ` (${saving})`}.
                </p>
              )}
              {ready.length > 0 && files.length > 1 && (
                <p>
                  {ready.length} {ready.length === 1 ? "video" : "videos"}, about {decimalSize(after)} in
                  total, from {decimalSize(before)}{saving && ` (${saving})`}.
                  {ready.length > 1 && overview && (overview.parallel > 1
                    ? ` Up to ${overview.parallel} run at once on this computer.`
                    : " They run one after another on this computer.")}
                </p>
              )}
              {single?.plan?.status === "already_fits" && (
                <p>{choices.customKind === "bitrate" && choices.target === "custom"
                  ? "This video already uses no more than that bitrate, so there is nothing to do."
                  : "This video is already under the limit, so there is nothing to do."}</p>
              )}
              {files.length > 1 && !ready.length && fitting.length > 0 && !tooLong.length && (
                <p>Every video is already small enough, so there is nothing to do.</p>
              )}
              {single?.plan?.status === "impossible" && (
                <p>This video is too long for that size. It needs at least {enough} MB.</p>
              )}
            </div>
            {single?.error && <div className="mt-2" role="alert"><ErrorBlock error={single.error} /></div>}
            {single?.plan && single.plan.notices.length > 0 && (
              <div className="mt-3 px-3"><NoticeList notices={single.plan.notices} /></div>
            )}
            {planError && <div className="mt-2" role="alert"><ErrorBlock error={planError} /></div>}

            <div className="mt-4 flex flex-wrap items-center gap-2">
              <Button variant="primary" onClick={start} disabled={!canStart}>
                {running || starting ? "Compressing…"
                  : ready.length > 1 ? `Compress ${ready.length} videos` : "Compress"}
              </Button>
              {running && (
                <Button variant="quiet" disabled={job!.cancelling}
                  onClick={() => api.cancelJob(job!.id).then(setJob).catch((e) => setError(asError(e)))}>
                  {job!.cancelling ? "Stopping…" : "Cancel"}
                </Button>
              )}
              {!locked && autoIsBetter && (
                <Button onClick={() => change({ resolution: "auto" })}>
                  {single?.plan ? `Use Auto (${single.plan.resolutions[0].width} × ${single.plan.resolutions[0].height})`
                    : "Use Auto"}
                </Button>
              )}
              {!locked && enough > 0 && (
                <Button onClick={() => change({ target: "custom", customKind: "size", customText: String(enough) })}>
                  Allow {enough} MB
                </Button>
              )}
              {finished.length > 1 && !isDesktop() && (
                <a className="btn btn-default" href={api.downloadAllUrl(job!.id)} download>Download all</a>
              )}
            </div>
          </section>
        </>
      )}

      {preview && (
        <OutputPreview output={preview} backLabel="Back to Compress" onClose={() => setPreview(null)} />
      )}
    </div>
  );
}
