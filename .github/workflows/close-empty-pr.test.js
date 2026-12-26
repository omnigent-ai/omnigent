const path = require("path");
const script = require(path.resolve(".github/workflows/close-empty-pr.js"));

const openPR = (overrides = {}) => ({
  number: 10,
  state: "open",
  draft: false,
  labels: [],
  changed_files: 0,
  ...overrides,
});

async function run({
  eventPR,
  prs = [openPR()],
  listedFiles = [],
  remaining = "4000",
} = {}) {
  const comments = [];
  const closed = [];
  const warnings = [];
  const byNumber = new Map(prs.map((pr) => [pr.number, pr]));
  const github = {
    rest: {
      pulls: {
        get: async ({ pull_number }) => ({
          data: byNumber.get(pull_number),
          headers: { "x-ratelimit-remaining": remaining },
        }),
        list: "pulls.list",
        listFiles: async () => ({ data: listedFiles }),
        update: async ({ pull_number, state }) =>
          closed.push({ pull_number, state }),
      },
      issues: {
        createComment: async ({ issue_number, body }) =>
          comments.push({ issue_number, body }),
      },
    },
    paginate: {
      iterator: async function* (method) {
        if (method === "pulls.list") yield { data: prs };
      },
    },
  };
  const context = {
    repo: { owner: "omnigent-ai", repo: "omnigent" },
    payload: eventPR ? { pull_request: eventPR } : {},
  };
  const core = { info: () => {}, warning: (message) => warnings.push(message) };
  await script({ context, github, core });
  return { comments, closed, warnings };
}

function assert(name, condition, detail) {
  console.log(
    `${condition ? "PASS" : "FAIL"}  ${name}${detail ? ` -- ${detail}` : ""}`,
  );
  if (!condition) process.exitCode = 1;
}

(async () => {
  let result = await run({ eventPR: openPR() });
  assert(
    "closes an empty ready PR from its own event, with a comment",
    result.closed.length === 1 &&
      result.closed[0].pull_number === 10 &&
      result.closed[0].state === "closed" &&
      result.comments.length === 1 &&
      result.comments[0].body === script.CLOSE_MESSAGE,
    JSON.stringify(result),
  );

  for (const [label, options] of [
    ["a PR with changes", { prs: [openPR({ changed_files: 2 })] }],
    ["a draft", { prs: [openPR({ draft: true })] }],
    [
      `a PR labelled ${script.EXEMPT_LABEL}`,
      { prs: [openPR({ labels: [{ name: script.EXEMPT_LABEL }] })] },
    ],
    ["a closed PR", { prs: [openPR({ state: "closed" })] }],
    ["a PR whose file list is not empty", { listedFiles: [{ filename: "a.py" }] }],
  ]) {
    result = await run({ ...options, eventPR: (options.prs ?? [openPR()])[0] });
    assert(
      `does not close ${label}`,
      result.closed.length === 0 && result.comments.length === 0,
      JSON.stringify(result),
    );
  }

  result = await run({
    prs: [
      openPR({ number: 1 }),
      openPR({ number: 2, changed_files: 5 }),
      openPR({ number: 3, draft: true }),
      openPR({ number: 4 }),
    ],
  });
  assert(
    "a manual sweep closes only the empty ready PRs",
    JSON.stringify(result.closed.map((pr) => pr.pull_number)) === "[1,4]",
    JSON.stringify(result),
  );

  result = await run({
    prs: [openPR({ number: 1 }), openPR({ number: 2 })],
    remaining: "50",
  });
  assert(
    "a sweep stops once the API budget runs low",
    result.closed.length === 1 && result.warnings.length === 1,
    JSON.stringify(result),
  );
})();
