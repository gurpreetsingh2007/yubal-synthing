import { basePath } from "@/lib/base-path";

export type AtlasSong = {
  id: string;
  title: string;
  artist: string;
  path: string;
  genre: string;
  mood: string;
  language: string;
  energy: number;
  themes: string[];
  description: string;
  x: number;
  y: number;
  z: number;
};

export type AtlasStatus = {
  state: string;
  message: string;
  analysed: number;
  pending: number;
  model: string;
  paused: boolean;
  failed: number;
};

export type AtlasData = { points: AtlasSong[]; umap_ready: boolean; status: AtlasStatus };

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${basePath}/api/atlas${path}`, init);
  if (!response.ok) throw new Error("Song atlas service is unavailable");
  return response.json() as Promise<T>;
}

export const getAtlas = () => request<AtlasData>("");
export const getNearest = (id: string) =>
  request<Array<AtlasSong & { score: number }>>(`/nearest/${encodeURIComponent(id)}`);
export const resumeAtlas = () => request<{ ok: boolean }>("/resume", { method: "POST" });
