"use strict";

// Records the local-file confirmation. With OMNIGENT_DESKTOP_NATIVE_DIALOGS=1 the real
// dialog shows and the test answers it with OS key events; otherwise the test answers it.
const { dialog } = require("electron");

const original = dialog.showMessageBox.bind(dialog);
global.localFilePrompts = [];
global.answerLocalFilePrompt = null;
global.localFilePromptPending = false;
dialog.showMessageBox = (...args) => {
  const options = args.length > 1 ? args[1] : args[0];
  if (!/^Open ".*" in the Browser pane\?$/.test(options?.message ?? "")) return original(...args);
  global.localFilePrompts.push({ ...options, parented: args.length > 1 });
  global.localFilePromptPending = true;
  if (process.env.OMNIGENT_DESKTOP_NATIVE_DIALOGS === "1") {
    return original(...args).finally(() => {
      global.localFilePromptPending = false;
    });
  }
  return new Promise((resolve) => {
    global.answerLocalFilePrompt = (response) => {
      global.answerLocalFilePrompt = null;
      global.localFilePromptPending = false;
      resolve({ response, checkboxChecked: false });
    };
  });
};
