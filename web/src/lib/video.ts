const VIDEO_EXTENSIONS = /\.(?:mp4|webm|mov|m4v|ogv|mkv)$/i;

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

/**
 * The name to test for a video extension. An HTTP(S) URL's query and fragment
 * are not part of its name; a workspace path is a literal filename, where `?`
 * and `#` are ordinary characters, as `allowedVideoType` reads it.
 */
function videoPathName(path: string): string {
  let name = path;
  if (/^(?:https?:)?\/\//i.test(path)) {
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
  if (!/^(?:https?:)?\/\//i.test(href)) return false;
  try {
    return isVideoFile(new URL(href.startsWith("//") ? `https:${href}` : href).pathname);
  } catch {
    return false;
  }
}
