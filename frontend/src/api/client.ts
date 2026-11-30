import type { z } from 'zod';
import { env } from '@/lib/env';

export type HttpMethod = 'GET' | 'POST';

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly path: string,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

async function transport(
  method: HttpMethod,
  path: string,
  body?: unknown,
  extraHeaders?: Record<string, string>,
): Promise<unknown> {
  if (env.useMock) {
    try {
      const { mockRequest } = await import('./mock/adapter');
      return await mockRequest(method, path, body);
    } catch (err) {
      const status = err instanceof Error && 'status' in err && typeof err.status === 'number' ? err.status : 500;
      throw new ApiError(`Request failed (${status})`, status, path);
    }
  }

  const isForm = body instanceof FormData;
  let response: Response;
  try {
    response = await fetch(`${env.apiBase}${path}`, {
      method,
      headers: {
        ...(isForm || body === undefined ? {} : { 'Content-Type': 'application/json' }),
        ...extraHeaders,
      },
      body: isForm ? body : body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError('Cannot reach the Jodi server', 0, path);
  }
  if (!response.ok) {
    // Show the server's reason (e.g. "Sarvam voice key not set: ...") instead of a bare status code.
    const detail = await response.json().then((d: { detail?: unknown }) => d.detail).catch(() => undefined);
    const message = typeof detail === 'string' ? detail : `Request failed (${response.status})`;
    throw new ApiError(message, response.status, path);
  }
  return response.json();
}

export async function request<S extends z.ZodTypeAny>(
  schema: S,
  method: HttpMethod,
  path: string,
  body?: unknown,
  headers?: Record<string, string>,
): Promise<z.output<S>> {
  const data = await transport(method, path, body, headers);
  const parsed = schema.safeParse(data);
  if (!parsed.success) {
    throw new ApiError('Unexpected response from the server', 200, path);
  }
  return parsed.data;
}
