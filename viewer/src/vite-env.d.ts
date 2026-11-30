/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Release data host, e.g. `https://data.elliej.dev` (see src/constants/urls.ts). Unset: `public/data/`. */
  readonly VITE_DATA_BASE_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
