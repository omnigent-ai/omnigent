"""Suggested shared-memory paths and entry conventions, independent of beta storage."""

#: Suggested shared-memory paths, not a write restriction.
PROJECT_MEMORY_LAYOUT = (
    ("key_design_docs/<slug>", "link, 2-3 line summary, status and date; never the document"),
    ("team_architecture_principles/<topic>", "shared architecture principles"),
    ("code_preferences/<language-or-area>", "coding conventions and preferences"),
    ("product_priorities", "one dated entry: goals in order and non-goals"),
    ("human_area_experts/<area>", "people to ask and their expertise"),
    ("decisions/<yyyy-mm-dd>-<slug>", "what, why, by whom and what was rejected"),
    ("gotchas/<area>", "pitfalls and workarounds"),
    ("workflows/<name>", "repeatable procedures"),
    ("resources", "useful links and references"),
    ("glossary", "project terms and meanings"),
)
PROJECT_MEMORY_FOLDERS = tuple(folder.partition("/")[0] for folder, _ in PROJECT_MEMORY_LAYOUT)
PROJECT_MEMORY_LAYOUT_HELP = (
    "Suggested layout under /project/: "
    + "; ".join(f"{folder}: {purpose}" for folder, purpose in PROJECT_MEMORY_LAYOUT)
    + "."
)
PROJECT_MEMORY_ENTRY_CONVENTIONS = (
    "One topic per entry; the first line says what it is. "
    "Record the source (person or ticket and date). Save a document's link and summary, "
    "not a copy. Use memory_list or memory_search first; update an existing entry instead "
    "of adding a near-duplicate. Use kebab-case slugs, no .md."
)
