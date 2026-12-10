export const argusApiUrl = import.meta.env.VITE_ARGUS_API_URL || "http://localhost:8000";

/** Headers every API request needs: the bearer token, when one is configured. */
export function apiHeaders(): Headers {
  const headers = new Headers();
  const token = import.meta.env.VITE_ARGUS_API_TOKEN;
  if (token) headers.set("Authorization", `Bearer ${token}`);
  return headers;
}

/** Fetch an API path with the token, and a JSON content type when there is a body. */
export function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = apiHeaders();
  if (init.body) headers.set("Content-Type", "application/json");
  return fetch(`${argusApiUrl}${path}`, { ...init, headers });
}
