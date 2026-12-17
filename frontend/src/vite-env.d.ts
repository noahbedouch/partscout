/// <reference types="vite/client" />

interface ImportMetaEnv {
  // The API's base URL in production (e.g. the Render service). Unset in development,
  // where Vite proxies /api to the local backend.
  readonly VITE_API_URL?: string
}
