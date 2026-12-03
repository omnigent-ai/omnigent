const VIDEO_EXTENSIONS = /\.(?:mp4|webm|mov|m4v|ogv|mkv)$/i;
const HTTP_URL_PREFIX = /^(?:https?:)?\/\//i;

export function formatVideoTime(seconds: number): string {
  const whole = Math.floor(seconds);
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

/** Recognize recording files without mistaking TypeScript's video/mp2t MIME for video. */
export function isVideoFile(path: string, contentType?: string | null): boolean {
  const type = contentType?.split(";")[0].trim().toLowerCase();
  if (type && type !== "application/octet-stream") {
    return type.startsWith("video/") && type !== "video/mp2t";
  }
  return VIDEO_EXTENSIONS.test(videoPathName(path));
}

/** Strip query/fragment for HTTP(S) URLs; keep literal `?`/`#` in workspace filenames. */
function videoPathName(path: string): string {
  let name = path;
  if (HTTP_URL_PREFIX.test(path)) {
    try {
      name = new URL(path.startsWith("//") ? `https:${path}` : path).pathname;
    } catch {
      return "";
    }
  }
  return name.slice(name.lastIndexOf("/") + 1);
}

/** Only direct HTTP media links may become remote players. */
export function isRemoteVideoUrl(href: string): boolean {
  return HTTP_URL_PREFIX.test(href) && isVideoFile(href);
}
