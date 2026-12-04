"use strict";

const api = window.omnigentCustomRequestHeaders;
const form = document.getElementById("form");
const rows = document.getElementById("rows");
const empty = document.getElementById("empty");
const addButton = document.getElementById("add");
const cancelButton = document.getElementById("cancel");
const saveButton = document.getElementById("save");
const errorText = document.getElementById("error");

function showError(message) {
  errorText.textContent = message ?? "";
}

function refreshEmptyState() {
  empty.hidden = rows.children.length > 0;
}

function addRow(header = { name: "", value: "" }) {
  const row = document.createElement("div");
  row.className = "row";

  const name = document.createElement("input");
  name.type = "text";
  name.className = "name";
  name.placeholder = "Header name";
  name.setAttribute("aria-label", "Header name");
  name.spellcheck = false;
  name.autocomplete = "off";
  name.value = header.name;

  const value = document.createElement("input");
  value.type = "text";
  value.className = "value";
  value.placeholder = "Value";
  value.setAttribute("aria-label", "Header value");
  value.spellcheck = false;
  value.autocomplete = "off";
  value.value = header.value;

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "secondary remove";
  remove.textContent = "Remove";
  remove.addEventListener("click", () => {
    row.remove();
    refreshEmptyState();
    showError(null);
  });

  row.append(name, value, remove);
  rows.append(row);
  refreshEmptyState();
  return name;
}

function readRows() {
  return [...rows.children].map((row) => ({
    name: row.querySelector(".name").value,
    value: row.querySelector(".value").value,
  }));
}

addButton.addEventListener("click", () => {
  showError(null);
  addRow().focus();
});

cancelButton.addEventListener("click", () => api?.close());
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  event.preventDefault();
  api?.close();
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!api) return;
  showError(null);
  saveButton.disabled = true;
  try {
    const result = await api.save(readRows());
    if (result?.ok) {
      api.close();
      return;
    }
    showError(result?.error ?? "Unable to save the headers.");
  } catch {
    showError("Unable to save the headers.");
  }
  saveButton.disabled = false;
});

async function load() {
  if (!api) {
    showError("Custom request headers are unavailable.");
    refreshEmptyState();
    return;
  }
  try {
    const headers = await api.get();
    for (const header of Array.isArray(headers) ? headers : []) addRow(header);
    saveButton.disabled = false;
  } catch {
    showError("Unable to load the saved headers.");
  }
  refreshEmptyState();
}

void load();
