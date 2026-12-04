import { absoluteTime, formatUploadTime } from "@/lib/relativeTime";

/** A file's readable upload time, with the exact time on hover. */
export function FileUploadTime({ createdAt }: { createdAt: number }) {
  return (
    <time
      dateTime={new Date(createdAt * 1000).toISOString()}
      title={absoluteTime(createdAt * 1000)}
    >
      {formatUploadTime(createdAt)}
    </time>
  );
}
