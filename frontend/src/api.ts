import type { Project, ProjectResponse, VideoPipeline } from "./types";

const API_BASE = "http://localhost:8420";

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`API ${res.status}: ${body}`);
  }
  return res.json();
}

export async function fetchProjects(): Promise<Project[]> {
  return request<Project[]>("/projects");
}

export async function createProject(data: {
  name: string;
  description?: string;
}): Promise<Project> {
  return request<Project>("/projects", {
    method: "POST",
    body: JSON.stringify(data),
  });
}

export async function getProject(id: string): Promise<ProjectResponse> {
  return request<ProjectResponse>(`/projects/${id}`);
}

export async function uploadVideos(
  id: string,
  paths: string[]
): Promise<{ added: number; total: number }> {
  return request(`/projects/${id}/upload-videos`, {
    method: "POST",
    body: JSON.stringify({ paths }),
  });
}

export async function uploadVideoFiles(
  id: string,
  files: File[]
): Promise<{ added: number; total: number }> {
  const formData = new FormData();
  for (const file of files) {
    formData.append("files", file);
  }
  const res = await fetch(`${API_BASE}/projects/${id}/upload-video-files`, {
    method: "POST",
    body: formData,
  });
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`API ${res.status}: ${body}`);
  }
  return res.json();
}

export async function uploadAsset(
  id: string,
  type: string,
  file: File
): Promise<{ path: string; type: string }> {
  const formData = new FormData();
  formData.append("file", file);
  const res = await fetch(
    `${API_BASE}/projects/${id}/upload-asset?type=${encodeURIComponent(type)}`,
    { method: "POST", body: formData }
  );
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`API ${res.status}: ${body}`);
  }
  return res.json();
}

export async function runStage(
  projectId: string,
  videoIndex: number,
  stage: string
): Promise<{ message: string }> {
  return request(`/projects/${projectId}/pipeline/${videoIndex}/${stage}`, {
    method: "POST",
  });
}

export async function runAllStages(
  projectId: string,
  videoIndex: number
): Promise<{ message: string }> {
  return request(`/projects/${projectId}/pipeline/${videoIndex}/all`, {
    method: "POST",
  });
}

export async function getVideoPipeline(
  projectId: string,
  videoStem: string
): Promise<VideoPipeline> {
  return request(`/projects/${projectId}/pipeline/${encodeURIComponent(videoStem)}`);
}

export function getPreviewUrl(
  projectId: string,
  videoStem: string,
  stage: string,
  formatName: string
): string {
  return `${API_BASE}/projects/${projectId}/preview/${encodeURIComponent(videoStem)}/${stage}/${formatName}`;
}

export async function deleteProject(id: string): Promise<void> {
  await fetch(`${API_BASE}/projects/${id}`, { method: "DELETE" });
}

export async function getSubtitles(
  projectId: string,
  videoStem: string
): Promise<{ srt: string; video: string }> {
  return request(`/projects/${projectId}/subtitles/${encodeURIComponent(videoStem)}`);
}

export async function saveSubtitles(
  projectId: string,
  videoStem: string,
  srt: string
): Promise<{ message: string }> {
  return request(`/projects/${projectId}/subtitles/${encodeURIComponent(videoStem)}`, {
    method: "PUT",
    body: JSON.stringify({ srt }),
  });
}

export async function approveSubtitles(
  projectId: string,
  videoStem: string
): Promise<{ message: string }> {
  return request(`/projects/${projectId}/subtitles/${encodeURIComponent(videoStem)}/approve`, {
    method: "POST",
  });
}

export async function continuePipeline(
  projectId: string,
  videoIndex: number
): Promise<{ message: string }> {
  return request(`/projects/${projectId}/pipeline/${videoIndex}/continue`, {
    method: "POST",
  });
}
