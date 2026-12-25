import { getAtlas, getNearest, resumeAtlas, type AtlasSong } from "@/api/atlas";
import { Button, Input } from "@heroui/react";
import { useEffect, useMemo, useRef, useState, type PointerEvent } from "react";

type ColorBy = "genre" | "mood" | "language";
const colors = ["#7c3aed", "#0ea5e9", "#f97316", "#10b981", "#e11d48", "#d4a72c", "#6366f1", "#14b8a6", "#db2777", "#84cc16"];
const color = (value: string, categories: string[]) => colors[categories.indexOf(value) % colors.length] ?? "#7c3aed";

function AtlasCanvas({ points, colorBy, onPick }: { points: AtlasSong[]; colorBy: ColorBy; onPick: (song: AtlasSong) => void }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const redraw = useRef<() => void>(() => undefined);
  const projected = useRef<Array<{ song: AtlasSong; x: number; y: number; r: number }>>([]);
  const camera = useRef({ yaw: 0.4, pitch: -0.22, zoom: 1, panX: 0, panY: 0, lastX: 0, lastY: 0, dragging: false, moved: false });
  const [hovered, setHovered] = useState<{ song: AtlasSong; x: number; y: number } | null>(null);
  const categories = useMemo(() => [...new Set(points.map((point) => point[colorBy]))].sort(), [points, colorBy]);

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
      const max = Math.max(1, ...points.flatMap((point) => [Math.abs(point.x), Math.abs(point.y), Math.abs(point.z)]));
      const scale = Math.min(bounds.width, bounds.height) * 0.34 / max * camera.current.zoom;
      const cy = Math.cos(camera.current.yaw), sy = Math.sin(camera.current.yaw);
      const cp = Math.cos(camera.current.pitch), sp = Math.sin(camera.current.pitch);
      projected.current = points.map((song) => {
        const x1 = song.x * cy - song.z * sy;
        const z1 = song.x * sy + song.z * cy;
        const y1 = song.y * cp - z1 * sp;
        const z2 = song.y * sp + z1 * cp;
        const perspective = 4 / Math.max(1, 4 + z2 / max);
        return { song, x: bounds.width / 2 + camera.current.panX + x1 * scale * perspective, y: bounds.height / 2 + camera.current.panY - y1 * scale * perspective, r: Math.max(3, 5 * perspective) };
      }).sort((a, b) => a.r - b.r);
      for (const point of projected.current) {
        context.beginPath();
        context.arc(point.x, point.y, point.r, 0, Math.PI * 2);
        context.fillStyle = color(point.song[colorBy], categories);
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
  }, [points, colorBy, categories]);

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
        camera.current.zoom = Math.max(0.35, Math.min(6, camera.current.zoom * (event.deltaY < 0 ? 1.12 : 0.89)));
        redraw.current();
      }}
      onDoubleClick={() => {
        camera.current = { ...camera.current, yaw: 0.4, pitch: -0.22, zoom: 1, panX: 0, panY: 0 };
        redraw.current();
      }}
    />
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
  const [selected, setSelected] = useState<AtlasSong | null>(null);
  const [nearest, setNearest] = useState<Array<AtlasSong & { score: number }>>([]);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    const refresh = () => getAtlas().then((next) => active && setData(next)).catch((reason: Error) => active && setError(reason.message));
    void refresh();
    const timer = setInterval(refresh, 15000);
    return () => { active = false; clearInterval(timer); };
  }, []);

  const points = useMemo(() => (data?.points ?? []).filter((point) => `${point.title} ${point.artist} ${point.genre} ${point.mood}`.toLowerCase().includes(query.toLowerCase())), [data, query]);
  const pick = (song: AtlasSong) => {
    setSelected(song);
    void getNearest(song.id).then(setNearest).catch(() => setNearest([]));
  };

  return <section className="space-y-5">
    <div>
      <h1 className="text-2xl font-semibold">Song atlas</h1>
      <p className="text-muted mt-1 text-sm">Drag to rotate, Shift-drag to pan, scroll to zoom, and double-click to reset.</p>
    </div>
    {error && <p className="text-danger text-sm">{error}</p>}
    {data && <div className="flex flex-wrap items-center gap-3 rounded-xl border border-separator p-3 text-sm">
      <span className="capitalize">{data.status.state}</span>
      <span className="text-muted">{data.status.message} · {data.status.analysed} analysed · {data.status.model}</span>
      {data.status.paused && <Button size="sm" onPress={() => void resumeAtlas()}>Resume worker</Button>}
    </div>}
    <div className="flex flex-wrap gap-3">
      <Input aria-label="Search songs" placeholder="Search title, artist, genre, mood" value={query} onChange={(event) => setQuery(event.target.value)} className="min-w-60 flex-1" />
      <label className="text-muted flex items-center gap-2 text-sm">Colour by
        <select aria-label="Colour points by" value={colorBy} onChange={(event) => setColorBy(event.target.value as ColorBy)} className="bg-background border-separator text-foreground rounded-lg border px-3 py-2">
          <option value="genre">Genre</option><option value="mood">Mood</option><option value="language">Language</option>
        </select>
      </label>
    </div>
    <div className="relative">
      <AtlasCanvas points={points} colorBy={colorBy} onPick={pick} />
      {data && !data.umap_ready && <div className="text-muted absolute inset-x-0 bottom-3 text-center text-xs">UMAP layout appears after four songs have been analysed.</div>}
    </div>
    <div className="flex flex-wrap gap-x-4 gap-y-2">
      {[...new Set(points.map((point) => point[colorBy]))].sort().map((category, _, all) => <span key={category} className="inline-flex items-center gap-1.5 text-xs"><i className="h-2.5 w-2.5 rounded-full" style={{ backgroundColor: color(category, all) }} />{category}</span>)}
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
