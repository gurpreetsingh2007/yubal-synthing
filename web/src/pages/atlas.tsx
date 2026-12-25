import { getAtlas, getNearest, resumeAtlas, type AtlasSong } from "@/api/atlas";
import { Button, Input } from "@heroui/react";
import { useEffect, useMemo, useRef, useState, type PointerEvent } from "react";

type ColorBy = "genre" | "mood" | "language";
const palette = ["#7c3aed", "#0ea5e9", "#f97316", "#10b981", "#e11d48", "#d4a72c", "#6366f1", "#14b8a6", "#db2777", "#84cc16"];

function colorFor(value: string, categories: string[]) {
  return palette[Math.max(0, categories.indexOf(value)) % palette.length] ?? "#7c3aed";
}

function AtlasCanvas({ points, colorBy, onPick }: { points: AtlasSong[]; colorBy: ColorBy; onPick: (song: AtlasSong) => void }) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const drawRef = useRef<() => void>(() => undefined);
  const view = useRef({ yaw: 0.4, pitch: -0.22, zoom: 1, panX: 0, panY: 0, dragX: 0, dragY: 0, down: false, moved: false });
  const projected = useRef<Array<{ song: AtlasSong; x: number; y: number; r: number }>>([]);
  const [hovered, setHovered] = useState<{ song: AtlasSong; x: number; y: number } | null>(null);
  const categories = useMemo(() => [...new Set(points.map((p) => p[colorBy]))].sort(), [points, colorBy]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const draw = () => {
      const rect = canvas.getBoundingClientRect();
      const dpr = window.devicePixelRatio || 1;
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, rect.width, rect.height);
      ctx.fillStyle = "#10131c";
      ctx.fillRect(0, 0, rect.width, rect.height);
      const max = Math.max(1, ...points.flatMap((p) => [Math.abs(p.x), Math.abs(p.y), Math.abs(p.z)]));
      const scale = Math.min(rect.width, rect.height) * 0.34 / max * view.current.zoom;
      const cosY = Math.cos(view.current.yaw), sinY = Math.sin(view.current.yaw);
      const cosP = Math.cos(view.current.pitch), sinP = Math.sin(view.current.pitch);
      projected.current = points.map((song) => {
        const x1 = song.x * cosY - song.z * sinY;
        const z1 = song.x * sinY + song.z * cosY;
        const y1 = song.y * cosP - z1 * sinP;
        const z2 = song.y * sinP + z1 * cosP;
        const perspective = 4 / Math.max(1, 4 + z2 / max);
        return { song, x: rect.width / 2 + view.current.panX + x1 * scale * perspective, y: rect.height / 2 + view.current.panY - y1 * scale * perspective, r: Math.max(3, 5 * perspective) };
      }).sort((a, b) => a.r - b.r);
      for (const p of projected.current) {
        ctx.beginPath(); ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
        ctx.fillStyle = colorFor(p.song[colorBy], categories); ctx.globalAlpha = 0.86; ctx.fill();
      }
      ctx.globalAlpha = 1;
    };
    drawRef.current = draw;
    draw();
    const observer = new ResizeObserver(draw); observer.observe(canvas);
    return () => observer.disconnect();
  }, [points, colorBy, categories]);

  const pointAt = (event: PointerEvent<HTMLCanvasElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const x = event.clientX - rect.left, y = event.clientY - rect.top;
    return projected.current.reduce<{ song: AtlasSong; d: number } | null>((best, p) => {
      const d = Math.hypot(p.x - x, p.y - y);
      return d < 18 && (!best || d < best.d) ? { song: p.song, d } : best;
    }, null);
  };

  return <div className="relative">
    <canvas ref={canvasRef} className="h-[62vh] min-h-[360px] w-full cursor-grab touch-none rounded-xl border border-white/10 active:cursor-grabbing"
      onPointerDown={(e) => { setHovered(null); e.currentTarget.setPointerCapture(e.pointerId); view.current.down = true; view.current.moved = false; view.current.dragX = e.clientX; view.current.dragY = e.clientY; }}
      onPointerMove={(e) => { if (!view.current.down) { const rect = e.currentTarget.getBoundingClientRect(); const found = pointAt(e); setHovered(found ? { song: found.song, x: e.clientX - rect.left, y: e.clientY - rect.top } : null); return; } const dx = e.clientX - view.current.dragX, dy = e.clientY - view.current.dragY; if (e.shiftKey || e.button === 1) { view.current.panX += dx; view.current.panY += dy; } else { view.current.yaw += dx * 0.008; view.current.pitch = Math.max(-1.45, Math.min(1.45, view.current.pitch + dy * 0.008)); } view.current.moved ||= Math.abs(dx) + Math.abs(dy) > 2; view.current.dragX = e.clientX; view.current.dragY = e.clientY; drawRef.current(); }}
      onPointerLeave={() => setHovered(null)}
      onPointerUp={(e) => { view.current.down = false; const found = pointAt(e); if (found && !view.current.moved) onPick(found.song); }}
      onWheel={(e) => { e.preventDefault(); view.current.zoom = Math.max(0.35, Math.min(6, view.current.zoom * (e.deltaY < 0 ? 1.12 : 0.89))); drawRef.current(); }}
      onDoubleClick={() => { view.current.yaw = 0.4; view.current.pitch = -0.22; view.current.zoom = 1; view.current.panX = 0; view.current.panY = 0; drawRef.current(); }} />
    {hovered && <div className="pointer-events-none absolute z-10 max-w-64 rounded-lg border border-white/15 bg-black/90 px-3 py-2 text-xs text-white shadow-xl" style={{ left: Math.min(hovered.x + 12, Math.max(8, (canvasRef.current?.clientWidth ?? 300) - 270)), top: Math.max(8, hovered.y - 62) }}><strong className="block">{hovered.song.title}</strong><span>{hovered.song.artist}</span><span className="block text-white/70">{hovered.song.genre} · {hovered.song.mood}</span></div>}
  </div>;
}

export function AtlasPage() {
  const [data, setData] = useState<Awaited<ReturnType<typeof getAtlas>> | null>(null);
  const [query, setQuery] = useState("");
  const [colorBy, setColorBy] = useState<ColorBy>("genre");
  const [selected, setSelected] = useState<AtlasSong | null>(null);
  const [nearest, setNearest] = useState<Array<AtlasSong & { score: number }>>([]);
  const [error, setError] = useState("");
  useEffect(() => { let active = true; const load = () => getAtlas().then((next) => active && setData(next)).catch((e: Error) => active && setError(e.message)); void load(); const timer = setInterval(load, 15000); return () => { active = false; clearInterval(timer); }; }, []);
  const points = useMemo(() => (data?.points ?? []).filter((p) => `${p.title} ${p.artist} ${p.genre} ${p.mood}`.toLowerCase().includes(query.toLowerCase())), [data, query]);
  const pick = (song: AtlasSong) => { setSelected(song); void getNearest(song.id).then(setNearest).catch(() => setNearest([])); };

  return <section className="space-y-5">
    <div><h1 className="text-2xl font-semibold">Song atlas</h1><p className="text-muted mt-1 text-sm">Explore your library by sound, mood, and language. Drag to rotate, Shift-drag to pan, scroll to zoom.</p></div>
    {error && <p className="text-danger text-sm">{error}</p>}
    {data && <div className="flex flex-wrap items-center gap-3 rounded-xl border border-separator p-3 text-sm"><span className="capitalize">{data.status.state}</span><span className="text-muted">{data.status.message} · {data.status.analysed} analysed</span>{data.status.state === "paused" && <Button size="sm" onPress={() => void resumeAtlas()}>Resume worker</Button>}{data.status.challenge_image && <img className="max-h-80 w-full rounded-lg object-contain" alt="Gemini is asking for sign in or human verification" src={`data:image/png;base64,${data.status.challenge_image}`} />}</div>}
    <div className="flex flex-wrap gap-3"><Input aria-label="Search songs" placeholder="Search title, artist, genre, mood" value={query} onChange={(e) => setQuery(e.target.value)} className="min-w-60 flex-1" /><label className="text-muted flex items-center gap-2 text-sm">Colour by <select aria-label="Colour points by" value={colorBy} onChange={(e) => setColorBy(e.target.value as ColorBy)} className="bg-background border-separator text-foreground rounded-lg border px-3 py-2"><option value="genre">Genre</option><option value="mood">Mood</option><option value="language">Language</option></select></label></div>
    <div className="relative"><AtlasCanvas points={points} colorBy={colorBy} onPick={pick} />{data && !data.umap_ready && <div className="text-muted absolute inset-x-0 bottom-3 text-center text-xs">UMAP layout appears after four songs have been analysed.</div>}</div>
    <div className="flex flex-wrap gap-x-4 gap-y-2">{[...new Set(points.map((p) => p[colorBy]))].sort().map((category) => <span key={category} className="inline-flex items-center gap-1.5 text-xs"><i className="h-2.5 w-2.5 rounded-full" style={{ backgroundColor: colorFor(category, [...new Set(points.map((p) => p[colorBy]))].sort()) }} />{category}</span>)}</div>
    {selected && <div className="border-separator bg-background rounded-xl border p-5"><button className="float-right text-muted" onClick={() => setSelected(null)} aria-label="Close song details">Close</button><h2 className="text-xl font-semibold">{selected.title}</h2><p className="text-muted">{selected.artist} · {selected.genre} · {selected.mood}</p><p className="mt-3">{selected.description}</p><p className="text-muted mt-2 text-sm">{selected.language} · Energy {selected.energy}/10 · {selected.themes.join(", ")}</p><h3 className="mt-5 font-medium">Nearest songs</h3><ul className="mt-2 space-y-1 text-sm">{nearest.map((song) => <li key={song.id}>{song.title} <span className="text-muted">— {song.artist} · {song.genre}</span></li>)}</ul></div>}
  </section>;
}
