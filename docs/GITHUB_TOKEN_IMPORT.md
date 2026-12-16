# Connecting GitHub with your own token

Per-user GitHub connect normally goes through a GitHub App (see
[GITHUB_APP_SETUP.md](GITHUB_APP_SETUP.md)). That needs someone who can
register the App and install it on the organizations that own your repos. When
nobody on the team can do that, a server operator can let each user connect
GitHub with a token they already have instead.

With this turned on, a signed-in user runs one command on their own computer:

```bash
omnigent github connect
```

The command reads the user's GitHub CLI login (`gh auth token`) and sends it to
the server, which checks it with GitHub and stores it encrypted for that user.
Their managed sandboxes then authenticate `git` and `gh` as them, exactly as
they do after the GitHub App connect.

---

## Turn it on (server operators)

1. Configure the credential store's cipher, the same one GitHub App connect
   uses: `OMNIGENT_CREDENTIAL_KMS_KEY_ID` or `OMNIGENT_CREDENTIAL_VAULT_KEY`.
   Without a cipher the server refuses to store GitHub tokens and logs an error
   at startup.
2. Set `OMNIGENT_GITHUB_TOKEN_IMPORT=1`.
3. Restart the server.

A GitHub App is not required. If one is also configured, both ways to connect
are offered: **Connect GitHub** in Settings, and `omnigent github connect`.

With the setting off (the default), `POST /v1/connections/github/token`
answers `404` and nothing else changes.

## Connect (users)

Sign in to the server with the Omnigent CLI first, then:

```bash
# Use your GitHub CLI login (run `gh auth login` first if needed).
omnigent github connect

# Or send a personal access token from stdin.
omnigent github connect --with-token < token.txt

omnigent github status
omnigent github disconnect
```

Accepted tokens:

| Token | Prefix | Notes |
| --- | --- | --- |
| GitHub CLI login | `gho_` | Must include the `repo` scope, which `gh auth login` grants by default. |
| Classic personal access token | `ghp_` | Must include the `repo` scope. |
| Fine-grained personal access token | `github_pat_` | GitHub does not report its permissions, so the server can't check them. In organizations that require approval, the token works only after an organization owner approves it. |

The server calls `GET /user` with the token before it stores anything. It
rejects a token GitHub refuses, a token without the `repo` scope, and any other
kind of token (for example a GitHub App's `ghu_` token, which only that App can
refresh). The token itself is never logged or returned.

Settings → Sandbox Integrations shows how the account was connected
("with your GitHub CLI login" or "with a personal access token") and keeps the
**Disconnect** button.

## Trade-offs

Read these before turning it on for a shared server.

- **Broader access than an App.** A GitHub CLI token or a classic PAT carries
  everything its scopes allow, across every organization the user belongs to.
  A GitHub App token is limited to the repositories the App is installed on.
  A fine-grained PAT limited to specific repositories is the narrowest option
  users have.
- **Long-lived.** GitHub CLI tokens and classic PATs without an expiry don't
  expire, and there is no refresh token. If a user revokes the token on GitHub
  their sandboxes lose access until they connect again. A PAT with an expiry
  stops working on that date.
- **It is the user's own credential.** Commits, pushes and pull requests made
  from sandboxes are made as that user, the same as with the App.
- **Organization policy still applies.** GitHub CLI is allowed in organizations
  that restrict OAuth apps, so a `gho_` token usually works where an
  unapproved App would not. SSO-enforced organizations still require the user
  to have authorized the token for SSO.

Prefer the GitHub App when you can get it installed. Use this when you can't.
