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
  total?: number;
  model: string;
  paused: boolean;
  failed: number;
  current_song?: string;
  last_success_at?: string | null;
  last_error?: string;
  retrying?: number;
  next_retry_at?: string | null;
  requests?: number;
  request_errors?: number;
  json_retries?: number;
  worker_count?: number;
  gateway_concurrency?: number | null;
  in_progress?: number;
  current_songs?: string[];
  resume_at?: string | null;
  opus_tagged?: number;
  opus_tag_errors?: number;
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
export const retryFailedAtlas = () => request<{ ok: boolean }>("/retry-failed", { method: "POST" });
