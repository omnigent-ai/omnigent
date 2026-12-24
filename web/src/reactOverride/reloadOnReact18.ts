/// <reference lib="dom" />
export function reloadOnReact18() {
  try {
    sessionStorage.setItem("omnigent:react19-failed", "1");
    location.reload();
  } catch {
    const fallback = new URL(location.href);
    fallback.searchParams.set("react", "18");
    location.replace(fallback.href);
  }
}
