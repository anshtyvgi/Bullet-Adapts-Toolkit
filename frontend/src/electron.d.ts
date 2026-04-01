export {};

declare global {
  interface Window {
    electronAPI?: {
      selectFile: (options?: {
        filters?: { name: string; extensions: string[] }[];
        multiple?: boolean;
      }) => Promise<string[] | null>;
      selectFiles: (options?: {
        filters?: { name: string; extensions: string[] }[];
      }) => Promise<string[] | null>;
      selectDirectory: () => Promise<string | null>;
    };
    __TAURI__?: unknown;
    __TAURI_INTERNALS__?: unknown;
  }
}
