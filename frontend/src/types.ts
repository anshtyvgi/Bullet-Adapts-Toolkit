export interface LogoConfig {
  bullet: string | null;
  show: string | null;
}

export interface OutroConfig {
  vertical: string | null;
  square: string | null;
  portrait_alt: string | null;
  landscape: string | null;
}

export interface SubtitleConfig {
  enabled: boolean;
  style: string;
}

export interface Project {
  id: string;
  project_name: string;
  description: string | null;
  created_at: string;
  logos: LogoConfig;
  outros: OutroConfig;
  transition_audio: string | null;
  subtitles: SubtitleConfig;
  input_videos: string[];
}

export interface StageFormats {
  [formatName: string]: {
    size_mb: number;
  };
}

export interface StageStatus {
  state: "idle" | "running" | "done" | "error";
  error?: string | null;
  formats: StageFormats;
}

export interface VideoPipeline {
  adapt: StageStatus;
  subtitle: StageStatus;
  subtitle_burn: StageStatus;
  logo: StageStatus;
  burn: StageStatus;
  final: { formats: StageFormats };
}

export type PipelineMap = Record<string, VideoPipeline>;

export interface ProjectResponse {
  project: Project;
  pipeline: PipelineMap;
}
