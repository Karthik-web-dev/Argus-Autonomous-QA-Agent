export interface ArtifactRef {
  path: string;
  url: string;
}

/**
 * The saved run files among ``paths``. Evidence records absolute paths on the agent's machine
 * (with backslashes on Windows) or run-relative ones; the API lists files relative to the run.
 */
export function savedArtifacts(paths: string[], artifacts: ArtifactRef[]): ArtifactRef[] {
  const wanted = paths.map((path) => `/${path.replaceAll("\\", "/").replace(/^\/+/, "")}`);
  return artifacts.filter((artifact) => wanted.some((path) => path.endsWith(`/${artifact.path}`)));
}
