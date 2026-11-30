const raw = import.meta.env;

export const env = {
  // Empty = same origin: the FastAPI app serves this build and the API together on one port.
  apiBase: typeof raw.VITE_API_BASE === 'string' ? raw.VITE_API_BASE : '',
  useMock: raw.VITE_USE_MOCK === 'true',
} as const;
