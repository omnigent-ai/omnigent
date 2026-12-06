import { useNowSelector } from "@/hooks/useNow";
import { relativeTime } from "@/lib/relativeTime";

export function FileEditedTime({ modifiedAt }: { modifiedAt: number }) {
  const label = useNowSelector((now) => relativeTime(modifiedAt * 1000, now.getTime()), {
    enabled: true,
  });
  return <span className="text-muted-foreground text-sm group-hover:invisible">{label}</span>;
}
