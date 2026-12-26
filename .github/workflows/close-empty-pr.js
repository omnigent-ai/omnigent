// Same exemption label the stale workflow honors.
const EXEMPT_LABEL = "pinned";
// A manual sweep stops before it spends the token's last requests.
const MIN_REMAINING_REQUESTS = 100;

const CLOSE_MESSAGE =
  "This PR has no changes against its base branch, so it is being closed. " +
  "If it is still needed, push the intended changes and reopen it. " +
  `Maintainers can add the \`${EXEMPT_LABEL}\` label to keep an empty PR open.`;

const isClosableCandidate = (pr) =>
  pr.state === "open" &&
  !pr.draft &&
  !(pr.labels ?? []).some((label) => label.name === EXEMPT_LABEL);

const remainingRequests = (headers) => {
  const remaining = Number(headers?.["x-ratelimit-remaining"]);
  return Number.isFinite(remaining) ? remaining : Infinity;
};

// Returns whether the PR was closed and how many API requests remain.
const closeIfEmpty = async ({ github, owner, repo, number }) => {
  const { data: pr, headers } = await github.rest.pulls.get({
    owner,
    repo,
    pull_number: number,
  });
  const remaining = remainingRequests(headers);
  if (!isClosableCandidate(pr) || pr.changed_files !== 0) {
    return { closed: false, remaining };
  }
  // Confirm from the file list too, so a stale count never closes real work.
  const { data: files } = await github.rest.pulls.listFiles({
    owner,
    repo,
    pull_number: number,
    per_page: 1,
  });
  if (files.length > 0) return { closed: false, remaining };

  await github.rest.issues.createComment({
    owner,
    repo,
    issue_number: number,
    body: CLOSE_MESSAGE,
  });
  await github.rest.pulls.update({
    owner,
    repo,
    pull_number: number,
    state: "closed",
  });
  return { closed: true, remaining };
};

module.exports = async ({ context, github, core }) => {
  const { owner, repo } = context.repo;
  const eventPR = context.payload.pull_request;
  if (eventPR) {
    if (!isClosableCandidate(eventPR)) return;
    const { closed } = await closeIfEmpty({
      github,
      owner,
      repo,
      number: eventPR.number,
    });
    if (closed) core.info(`Closed empty PR #${eventPR.number}`);
    return;
  }

  // Manual sweep: the list omits diff stats, so each candidate is read once.
  const closedNumbers = [];
  for await (const { data: prs } of github.paginate.iterator(
    github.rest.pulls.list,
    { owner, repo, state: "open", per_page: 100 },
  )) {
    for (const pr of prs) {
      if (!isClosableCandidate(pr)) continue;
      const { closed, remaining } = await closeIfEmpty({
        github,
        owner,
        repo,
        number: pr.number,
      });
      if (closed) closedNumbers.push(pr.number);
      if (remaining < MIN_REMAINING_REQUESTS) {
        core.warning(
          `Stopping the sweep with ${remaining} API requests left; run it again later.`,
        );
        core.info(`Closed ${closedNumbers.length} empty PR(s): ${closedNumbers.join(", ")}`);
        return;
      }
    }
  }
  core.info(`Closed ${closedNumbers.length} empty PR(s): ${closedNumbers.join(", ")}`);
};

module.exports.CLOSE_MESSAGE = CLOSE_MESSAGE;
module.exports.EXEMPT_LABEL = EXEMPT_LABEL;
