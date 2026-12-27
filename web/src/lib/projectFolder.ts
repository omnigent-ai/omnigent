/** Where a new project's default working directory goes on a connected host. */
export const PROJECT_FOLDER_PARENT = "~/omnigent-projects";

const SLUG_LIMIT = 60;
// Bounds the search for a free name; a host with this many taken folders gets an error.
const MAX_ATTEMPTS = 50;

/** A folder name for *name*: lowercase letters and digits, joined by single dashes. */
export function projectFolderSlug(name: string): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .slice(0, SLUG_LIMIT)
    .replace(/^-+|-+$/g, "");
  return slug || "project";
}

/**
 * Create the project's default folder with *create*, adding `-2`, `-3`, … while
 * the name is taken, and return the created path.
 */
export async function createProjectFolder(
  name: string,
  create: (path: string) => Promise<string>,
  attempt = 1,
): Promise<string> {
  const slug = projectFolderSlug(name);
  const folder = attempt === 1 ? slug : `${slug}-${attempt}`;
  try {
    return await create(`${PROJECT_FOLDER_PARENT}/${folder}`);
  } catch (error) {
    const taken = error instanceof Error && error.message.toLowerCase().includes("already exists");
    if (!taken || attempt >= MAX_ATTEMPTS) throw error;
    return createProjectFolder(name, create, attempt + 1);
  }
}
