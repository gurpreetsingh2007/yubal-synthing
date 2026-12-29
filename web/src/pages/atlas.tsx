import { getAtlas, getNearest, resumeAtlas, retryFailedAtlas, type AtlasSong } from "@/api/atlas";
import { Button, Input } from "@heroui/react";
import { useCallback, useEffect, useMemo, useRef, useState, type PointerEvent } from "react";

type ColorBy = "genre" | "mood" | "language";
function categoryPalette(count: number) {
  return Array.from({ length: count }, (_, index) => {
    const hue = (index * 137.508) % 360;
    const saturation = [82, 94, 72][Math.floor(index / 17) % 3];
    const lightness = [56, 48, 64][Math.floor(index / 51) % 3];
    return `hsl(${hue.toFixed(3)} ${saturation}% ${lightness}%)`;
  });
}

const color = (value: string, categories: string[], palette: string[]) => palette[categories.indexOf(value)] ?? "#7c3aed";

function categoryGroup(value: string) {
  const firstPart = value.split(/[/,]/, 1)[0]?.trim() ?? value.trim();
  return firstPart.split(/\s+/, 1)[0] || "Other";
}

function AtlasCanvas({ points, categories, palette, colorBy, focusId, onPick }: { points: AtlasSong[]; categories: string[]; palette: string[]; colorBy: ColorBy; focusId: string | null; onPick: (song: AtlasSong) => void }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const redraw = useRef<() => void>(() => undefined);
  const projected = useRef<Array<{ song: AtlasSong; x: number; y: number; r: number }>>([]);
  const camera = useRef({ yaw: 0.4, pitch: -0.22, zoom: 1, panX: 0, panY: 0, lastX: 0, lastY: 0, dragging: false, moved: false });
  const [hovered, setHovered] = useState<{ song: AtlasSong; x: number; y: number } | null>(null);
  useEffect(() => {
    const element = canvas.current;
    const context = element?.getContext("2d");
    if (!element || !context) return;
    const draw = () => {
      const bounds = element.getBoundingClientRect();
      const ratio = window.devicePixelRatio || 1;
      element.width = Math.round(bounds.width * ratio);
      element.height = Math.round(bounds.height * ratio);
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      context.fillStyle = "#10131c";
      context.fillRect(0, 0, bounds.width, bounds.height);
      const center = points.length
        ? points.reduce((sum, point) => ({ x: sum.x + point.x / points.length, y: sum.y + point.y / points.length, z: sum.z + point.z / points.length }), { x: 0, y: 0, z: 0 })
        : { x: 0, y: 0, z: 0 };
      const max = Math.max(1, ...points.flatMap((point) => [Math.abs(point.x - center.x), Math.abs(point.y - center.y), Math.abs(point.z - center.z)]));
      const scale = Math.min(bounds.width, bounds.height) * 0.34 / max * camera.current.zoom;
      const cy = Math.cos(camera.current.yaw), sy = Math.sin(camera.current.yaw);
      const cp = Math.cos(camera.current.pitch), sp = Math.sin(camera.current.pitch);
      projected.current = points.map((song) => {
        const x = song.x - center.x, y = song.y - center.y, z = song.z - center.z;
        const x1 = x * cy - z * sy;
        const z1 = x * sy + z * cy;
        const y1 = y * cp - z1 * sp;
        const z2 = y * sp + z1 * cp;
        const perspective = 4 / Math.max(1, 4 + z2 / max);
        return { song, x: bounds.width / 2 + camera.current.panX + x1 * scale * perspective, y: bounds.height / 2 + camera.current.panY - y1 * scale * perspective, r: Math.max(4, 6 * perspective) };
      }).sort((a, b) => a.r - b.r);
      for (const point of projected.current) {
        context.beginPath();
        context.arc(point.x, point.y, point.r, 0, Math.PI * 2);
        context.fillStyle = color(point.song[colorBy], categories, palette);
        context.globalAlpha = 0.88;
        context.fill();
      }
      context.globalAlpha = 1;
    };
    redraw.current = draw;
    draw();
    const observer = new ResizeObserver(draw);
    observer.observe(element);
    return () => observer.disconnect();
  }, [points, colorBy, categories, palette]);

  useEffect(() => {
    if (!focusId || !canvas.current) return;
    const point = projected.current.find((entry) => entry.song.id === focusId);
    if (!point) return;
    const bounds = canvas.current.getBoundingClientRect();
    camera.current.panX += bounds.width / 2 - point.x;
    camera.current.panY += bounds.height / 2 - point.y;
    redraw.current();
  }, [focusId, points]);

  const zoomBy = (factor: number) => {
    camera.current.zoom = Math.max(0.35, Math.min(6, camera.current.zoom * factor));
    redraw.current();
  };

  const resetCamera = () => {
    camera.current = { ...camera.current, yaw: 0.4, pitch: -0.22, zoom: 1, panX: 0, panY: 0 };
    redraw.current();
  };

  const pointAt = (event: PointerEvent<HTMLCanvasElement>) => {
    const bounds = event.currentTarget.getBoundingClientRect();
    const x = event.clientX - bounds.left;
    const y = event.clientY - bounds.top;
    return projected.current.reduce<{ song: AtlasSong; distance: number } | null>((nearest, point) => {
      const distance = Math.hypot(point.x - x, point.y - y);
      return distance < 18 && (!nearest || distance < nearest.distance) ? { song: point.song, distance } : nearest;
    }, null);
  };

  return <div className="relative">
    <canvas
      ref={canvas}
      aria-label="Interactive three-dimensional song map"
      className="h-[62vh] min-h-[360px] w-full cursor-grab touch-none rounded-xl border border-white/10 active:cursor-grabbing"
      onPointerDown={(event) => {
        setHovered(null);
        event.currentTarget.setPointerCapture(event.pointerId);
        camera.current.dragging = true;
        camera.current.moved = false;
        camera.current.lastX = event.clientX;
        camera.current.lastY = event.clientY;
      }}
      onPointerMove={(event) => {
        if (!camera.current.dragging) {
          const point = pointAt(event);
          const bounds = event.currentTarget.getBoundingClientRect();
          setHovered(point ? { song: point.song, x: event.clientX - bounds.left, y: event.clientY - bounds.top } : null);
          return;
        }
        const dx = event.clientX - camera.current.lastX;
        const dy = event.clientY - camera.current.lastY;
        if (event.shiftKey) {
          camera.current.panX += dx;
          camera.current.panY += dy;
        } else {
          camera.current.yaw += dx * 0.008;
          camera.current.pitch = Math.max(-1.45, Math.min(1.45, camera.current.pitch + dy * 0.008));
        }
        camera.current.moved ||= Math.abs(dx) + Math.abs(dy) > 2;
        camera.current.lastX = event.clientX;
        camera.current.lastY = event.clientY;
        redraw.current();
      }}
      onPointerLeave={() => setHovered(null)}
      onPointerUp={(event) => {
        camera.current.dragging = false;
        const point = pointAt(event);
        if (point && !camera.current.moved) onPick(point.song);
      }}
      onWheel={(event) => {
        event.preventDefault();
        zoomBy(event.deltaY < 0 ? 1.12 : 0.89);
      }}
      onDoubleClick={resetCamera}
    />
    <div className="absolute right-3 top-3 flex items-center gap-1 rounded-xl border border-white/10 bg-black/70 p-1 shadow-lg">
      <button className="rounded-lg px-3 py-2 text-sm text-white hover:bg-white/10" aria-label="Zoom in" onClick={() => zoomBy(1.25)}>+</button>
      <button className="rounded-lg px-3 py-2 text-sm text-white hover:bg-white/10" aria-label="Zoom out" onClick={() => zoomBy(0.8)}>−</button>
      <button className="rounded-lg px-3 py-2 text-xs text-white hover:bg-white/10" onClick={resetCamera}>Reset view</button>
    </div>
    <div className="pointer-events-none absolute left-3 top-3 rounded-lg bg-black/60 px-3 py-2 text-xs text-white/75">{points.length} songs · drag to rotate · Shift-drag to pan</div>
    {hovered && <div className="pointer-events-none absolute z-10 max-w-64 rounded-lg border border-white/15 bg-black/90 px-3 py-2 text-xs text-white shadow-xl" style={{ left: Math.min(hovered.x + 12, Math.max(8, (canvas.current?.clientWidth ?? 300) - 270)), top: Math.max(8, hovered.y - 62) }}>
      <strong className="block">{hovered.song.title}</strong>
      <span>{hovered.song.artist}</span>
      <span className="block text-white/70">{hovered.song.genre} · {hovered.song.mood}</span>
    </div>}
  </div>;
}

export function AtlasPage() {
  const [data, setData] = useState<Awaited<ReturnType<typeof getAtlas>> | null>(null);
  const [query, setQuery] = useState("");
  const [colorBy, setColorBy] = useState<ColorBy>("genre");
  const [categoryFilter, setCategoryFilter] = useState<{ type: "group" | "category"; value: string } | null>(null);
  const [selected, setSelected] = useState<AtlasSong | null>(null);
  const [nearest, setNearest] = useState<Array<AtlasSong & { score: number }>>([]);
  const [error, setError] = useState("");

  const refresh = useCallback(() => {
    void getAtlas().then((next) => { setData(next); setError(""); }).catch((reason: Error) => setError(reason.message));
  }, []);

  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 10000);
    return () => clearInterval(timer);
  }, [refresh]);

  const categories = useMemo(() => [...new Set((data?.points ?? []).map((point) => point[colorBy]))].sort(), [data, colorBy]);
  const palette = useMemo(() => categoryPalette(categories.length), [categories.length]);
  const categoryGroups = useMemo(() => {
    const counts = new Map<string, number>();
    for (const point of data?.points ?? []) counts.set(point[colorBy], (counts.get(point[colorBy]) ?? 0) + 1);
    const groups = new Map<string, Array<{ name: string; count: number }>>();
    for (const category of categories) {
      const root = categoryGroup(category);
      groups.set(root, [...(groups.get(root) ?? []), { name: category, count: counts.get(category) ?? 0 }]);
    }
    return [...groups.entries()].sort(([left], [right]) => left.localeCompare(right)).map(([name, children]) => ({
      name,
      count: children.reduce((sum, child) => sum + child.count, 0),
      children,
    }));
  }, [categories, colorBy, data]);
  const points = useMemo(() => (data?.points ?? []).filter((point) => {
    const matchesSearch = `${point.title} ${point.artist} ${point.genre} ${point.mood} ${point.language}`.toLowerCase().includes(query.toLowerCase());
    const category = point[colorBy];
    const matchesCategory = !categoryFilter || (categoryFilter.type === "category"
      ? category === categoryFilter.value
      : categoryGroup(category) === categoryFilter.value);
    return matchesSearch && matchesCategory;
  }), [categoryFilter, colorBy, data, query]);
  const status = data?.status;
  const total = status?.total ?? ((status?.analysed ?? 0) + (status?.pending ?? 0) + (status?.failed ?? 0));
  const progress = total ? Math.min(100, Math.round(((status?.analysed ?? 0) / total) * 100)) : 0;
  const pick = (song: AtlasSong) => {
    setSelected(song);
    void getNearest(song.id).then(setNearest).catch(() => setNearest([]));
  };

  const runAction = (action: () => Promise<{ ok: boolean }>) => {
    void action().then(refresh).catch((reason: Error) => setError(reason.message));
  };

  return <section className="space-y-5">
    <div>
      <h1 className="text-2xl font-semibold">Song atlas</h1>
      <p className="text-muted mt-1 text-sm">Drag to rotate, Shift-drag to pan, scroll to zoom, and double-click to reset.</p>
    </div>
    {error && <p className="text-danger text-sm">{error}</p>}
    {status && <div className="border-separator bg-background space-y-4 rounded-xl border p-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2 text-sm font-medium"><span className={`h-2.5 w-2.5 rounded-full ${status.paused ? "bg-amber-400" : status.state === "error" ? "bg-red-500" : "bg-emerald-500"}`} />{status.state}</div>
          <p className="text-muted mt-1 truncate text-sm">{status.current_song || status.message}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          {status.paused && <Button size="sm" onPress={() => runAction(resumeAtlas)}>Resume worker</Button>}
          {status.failed > 0 && <Button size="sm" variant="secondary" onPress={() => runAction(retryFailedAtlas)}>Retry failed songs ({status.failed})</Button>}
        </div>
      </div>
      <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
        <Stat label="Library" value={total} detail="songs found" />
        <Stat label="Analysed" value={status.analysed} detail={`${progress}% complete`} />
        <Stat label="Remaining" value={status.pending} detail={`${status.in_progress ?? 0} in progress · ${status.retrying ?? 0} retrying`} />
        <Stat label="Needs review" value={status.failed} detail={`${status.json_retries ?? 0} JSON retries this run`} />
      </div>
      <div className="h-2 overflow-hidden rounded-full bg-white/10"><div className="h-full rounded-full bg-violet-500 transition-[width]" style={{ width: `${progress}%` }} /></div>
      <div className="text-muted flex flex-wrap gap-x-5 gap-y-1 text-xs">
        <span>Model: {status.model}</span>
        <span>Workers: {status.in_progress ?? 0} active of {status.worker_count ?? 1}</span>
        {status.gateway_concurrency !== undefined && <span>Gateway slots: {status.gateway_concurrency === 0 ? "unlimited" : status.gateway_concurrency}</span>}
        <span>Gateway calls this run: {status.requests ?? 0}</span>
        <span>Call errors: {status.request_errors ?? 0}</span>
        {status.last_success_at && <span>Last completed: {new Date(status.last_success_at).toLocaleString()}</span>}
        {status.next_retry_at && <span>Next retry: {new Date(status.next_retry_at).toLocaleTimeString()}</span>}
        {status.resume_at && <span>Automatic retry: {new Date(status.resume_at).toLocaleTimeString()}</span>}
        <span>Opus files tagged: {status.opus_tagged ?? 0}</span>
        {(status.opus_tag_errors ?? 0) > 0 && <span className="text-amber-300">Tag write issues: {status.opus_tag_errors}</span>}
        {status.last_error && <span className="text-amber-300">Last issue: {status.last_error}</span>}
      </div>
    </div>}
    <div className="flex flex-wrap gap-3">
      <Input aria-label="Search songs" placeholder="Search title, artist, genre, mood" value={query} onChange={(event) => setQuery(event.target.value)} className="min-w-60 flex-1" />
      <label className="text-muted flex items-center gap-2 text-sm">Colour by
        <select aria-label="Colour points by" value={colorBy} onChange={(event) => { setColorBy(event.target.value as ColorBy); setCategoryFilter(null); }} className="bg-background border-separator text-foreground rounded-lg border px-3 py-2">
          <option value="genre">Genre</option><option value="mood">Mood</option><option value="language">Language</option>
        </select>
      </label>
    </div>
    <section className="border-separator bg-background rounded-xl border p-3">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div><h2 className="font-medium capitalize">{colorBy} tree</h2><p className="text-muted text-xs">Choose a branch or category to filter the map.</p></div>
        {categoryFilter && <Button size="sm" variant="secondary" onPress={() => setCategoryFilter(null)}>Clear category filter</Button>}
      </div>
      <div className="grid max-h-64 gap-1 overflow-y-auto sm:grid-cols-2 xl:grid-cols-3">
        {categoryGroups.map((group) => <details key={group.name} open={categoryFilter?.type === "group" ? categoryFilter.value === group.name : categoryFilter?.type === "category" && categoryGroup(categoryFilter.value) === group.name} className="rounded-lg border border-separator/60 px-2 py-1.5">
          <summary className="flex cursor-pointer list-none items-center gap-2 text-sm">
            <i className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ backgroundColor: color(group.children[0]?.name ?? group.name, categories, palette) }} />
            <span className="min-w-0 flex-1 truncate font-medium">{group.name}</span>
            <span className="text-muted text-xs">{group.children.length} · {group.count}</span>
          </summary>
          <button className={`hover:bg-white/8 mt-1 w-full rounded px-2 py-1 text-left text-xs ${categoryFilter?.type === "group" && categoryFilter.value === group.name ? "bg-violet-500/15" : ""}`} onClick={() => setCategoryFilter(categoryFilter?.type === "group" && categoryFilter.value === group.name ? null : { type: "group", value: group.name })}>Show all {group.name} songs</button>
          <div className="ml-2 border-l border-separator/70 pl-2">
            {group.children.map((child) => <button key={child.name} className={`hover:bg-white/8 flex w-full items-center gap-2 rounded px-2 py-1 text-left text-xs ${categoryFilter?.type === "category" && categoryFilter.value === child.name ? "bg-violet-500/15" : ""}`} onClick={() => setCategoryFilter(categoryFilter?.type === "category" && categoryFilter.value === child.name ? null : { type: "category", value: child.name })}>
              <i className="h-2 w-2 shrink-0 rounded-full" style={{ backgroundColor: color(child.name, categories, palette) }} />
              <span className="min-w-0 flex-1 truncate">{child.name}</span><span className="text-muted">{child.count}</span>
            </button>)}
          </div>
        </details>)}
      </div>
    </section>
    <div className="grid gap-4 xl:grid-cols-[minmax(0,1fr)_20rem]">
      <div className="relative min-w-0">
        <AtlasCanvas points={points} categories={categories} palette={palette} colorBy={colorBy} focusId={selected?.id ?? null} onPick={pick} />
        {data && !data.umap_ready && <div className="text-muted pointer-events-none absolute inset-x-3 bottom-3 text-center text-xs">A spatial layout appears after four songs have been analysed.</div>}
      </div>
      <aside className="border-separator bg-background rounded-xl border p-3">
        <div className="mb-3 flex items-center justify-between"><h2 className="font-medium">Songs</h2><span className="text-muted text-xs">{points.length} shown</span></div>
        <div className="max-h-[62vh] space-y-1 overflow-y-auto">
          {points.map((song) => <button key={song.id} onClick={() => pick(song)} className={`hover:bg-white/8 w-full rounded-lg px-3 py-2 text-left ${selected?.id === song.id ? "bg-violet-500/15" : ""}`}>
            <span className="block truncate text-sm font-medium">{song.title}</span>
            <span className="text-muted block truncate text-xs">{song.artist} · {song.genre}</span>
          </button>)}
          {!points.length && <p className="text-muted px-3 py-6 text-center text-sm">{data?.status.pending ? "Songs will appear as analysis completes." : "No matching songs yet."}</p>}
        </div>
      </aside>
    </div>
    {selected && <div className="border-separator bg-background rounded-xl border p-5">
      <button className="float-right text-muted" onClick={() => setSelected(null)} aria-label="Close song details">Close</button>
      <h2 className="text-xl font-semibold">{selected.title}</h2>
      <p className="text-muted">{selected.artist} · {selected.genre} · {selected.mood}</p>
      <p className="mt-3">{selected.description}</p>
      <p className="text-muted mt-2 text-sm">{selected.language} · Energy {selected.energy}/10 · {selected.themes.join(", ")}</p>
      <h3 className="mt-5 font-medium">Nearest songs</h3>
      <ul className="mt-2 space-y-1 text-sm">{nearest.map((song) => <li key={song.id}>{song.title} <span className="text-muted">— {song.artist} · {song.genre}</span></li>)}</ul>
    </div>}
  </section>;
}

function Stat({ label, value, detail }: { label: string; value: number; detail: string }) {
  return <div className="rounded-lg border border-separator/70 px-3 py-2.5">
    <div className="text-muted text-xs">{label}</div>
    <div className="mt-1 text-xl font-semibold tabular-nums">{value}</div>
    <div className="text-muted mt-0.5 truncate text-xs">{detail}</div>
  </div>;
}
