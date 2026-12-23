# Set up a Factory project

Factory gives your project a ticket board and a Lead who coordinates a team
of agents. As the owner, you confirm the team plan in chat and separately
accept the **mandate**, the instructions every agent follows.
For a team that works on a shared repository, see the
[example configuration](#example-configuration-for-a-software-team).

## Enable Factory

You need access to Factory with guided setup available and an agent that can
run on your chosen host. For a connected host, make sure it's online and
choose an absolute working directory on that host, such as `/work/docs`.
A managed sandbox can provide its own workspace.

- **New project** — In the sidebar, select **New project**, enter a name,
  and choose a host or sandbox under **Run on**. If you're using a folder,
  check the **Working directory**. Leave **Factory** on, check the agent,
  and select **Create**.
- **Existing project** — Open **Project settings** for a project you own.
  Save the host and working directory, then turn on **Factory**. The switch
  saves immediately.

If the Factory switch is missing, check that you own the project and that
Factory is available for your account.

## Start with the Lead

On **Board**, select **Set up my project**. If you're already in the Lead's
chat, select **Help me set up my team** or send a brief like this one.

> Help me set up a team to keep our installation guide accurate for new
> users. Only change documentation. Have a reviewer check each command,
> and leave publishing to me.

Answer any remaining questions about goals, scope, review and workflow.
If setup is already underway, continue in the same chat. The setup prompt
is for projects with no mandate and only the Lead on the team.

## Confirm the plan and the instructions

1. **Review the plan in chat.** Check the scope, first tickets, proposed
   roles and who reviews the work. Check any changes to the board stages.
   Ask for revisions or explicitly tell the Lead to go ahead with the plan.
   The Lead can then create the agreed roles and start their sessions.
2. **Check the setup summary.** Compare the team card with the plan. If a
   session failed to start, correct the issue the Lead reports and ask it
   to retry that role.
3. **Open the mandate proposal in chat.** Read the full text, including
   what agents must leave alone, when they need approval and whom to ask.
   Select **Accept** to replace the project instructions with the proposal,
   or choose **Edit** and then **Save as mandate**. You can also **Reject**
   the proposal and ask the Lead for a revision.

## Check the project

- In **Config → Mandate**, verify the saved instructions. If the board
  says a proposal is waiting, select **Review** to resolve it.
- In **Config → Agent teams**, check the roles and open **Routing** to
  verify the reviewer.
- Return to **Board** and check the stage columns. An empty board is normal
  after setup. When you're ready, ask the Lead to file the first agreed
  ticket and check that it appears on the board.

## Example configuration for a software team

For a small repository team, give the Lead a brief like this during setup.

> Keep changes small and easy to review. Follow the repository's contributor
> guide. Have the Lead triage each ticket, an Engineer prepare one pull
> request in its own worktree, and a Reviewer check the exact commit and
> report findings on the ticket. Ask a person before starting risky work
> such as a database migration. Leave merging and deployment to people.

After confirming the plan, open **Config** to check the settings below.
These are suggestions you can adapt to your project.

### Set up independent review

1. In **Stages**, check the default sequence of **Open → Working → Review →
   Done**. Set **Review stage** to **Review** if needed. For this workflow,
   return tickets with findings to **Working** and move code tickets to
   **Done** after the pull request merges.
2. In **Agent teams**, check the Lead's **Charter** and each role's
   **Instructions**. Give the Engineer responsibility for fixes and ask the
   Reviewer to report findings with file and line references.
3. In **Agent teams → Routing**, choose the Lead under **Receives routed
   events**. If setup didn't select the Reviewer, use **Add reviewer**.
   Tickets entering the review stage go to the selected reviewers. Check
   that the Reviewer has a running session.

### Decide when to ask for approval

Define **Ticket kinds** before creating rules that depend on them. For
example, ask for reproduction steps on **Bug** tickets and a source check
on **Docs** tickets.

Only the owner can edit **Approvals**. If the list is empty and the template
is available, choose **Preview software development template**, select the
rules you want, then **Apply template**. Review the conditions and timing
for each rule. Here's one way to configure them.

| Approval | Which tickets | When to ask |
| --- | --- | --- |
| Risk approval | Any ticket with a `risk` label | Before starting |
| Product approval | Features requested by someone other than the owner | Before starting |
| Technical review | Work that produces a commit | Before completing |
| Owner approval | Tickets matching **External requester** | Before completing |

For **Technical review**, select the kinds that produce commits. To cover
unclassified tickets too, choose **Add OR group** and select **No kind**.
If you want the Reviewer's session to sign, check that the rule says
**Owner or reviewer · exact commit**. Choosing specific people or access
levels replaces that default. A ticket can reach the Reviewer while still
requiring a person's sign-off. Ask for a fresh review after each new commit.

Pending approvals don't prevent a move to **Done**. A sign-off doesn't
authorize a merge or deployment. Keep branch protection and required checks
in your repository.

### Try one ticket

Check **Ownership & access** for who can change the project and **Advanced**
for the host, worktree and agent defaults. Then ask the Lead to file a small
documentation correction. Check its kind and acceptance criteria in **Open**,
follow the pull request into **Review**, and compare the reviewed commit with
the pull request's latest commit. If the ticket stalls, check the review
stage, reviewer session and approval rule before adding another role.
