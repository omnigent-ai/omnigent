"use strict";

/** `promise`, or a rejection with `message` after `ms` (its timer doesn't keep the app alive). */
function withTimeout(promise, ms, message) {
  let timer;
  const late = new Promise((_resolve, reject) => {
    timer = setTimeout(() => reject(new Error(message)), ms);
    timer.unref?.();
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

module.exports = { withTimeout };
