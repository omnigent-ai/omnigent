// A pull request's chosen account that the host can't sign in as. The host refuses every read
// and write as another account and says so with `selected_account_signed_in: false`; here that
// login leaves `selected_account`, so nothing takes it for the account in use, and moves to
// `unavailable_account`, which only the page's account recovery reads.

/** The account fields an info payload's `auth` carries. */
export interface SignedOutAccountAuth {
  selected_account: string | null;
  /** False when `selected_account` is a chosen account the host can't sign in as. */
  selected_account_signed_in?: boolean;
  /** The chosen account the host can't sign in as, set by {@link withSignedOutAccountGated}. */
  unavailable_account?: string | null;
}

/** The info payload's own fields that name an account. */
interface SignedOutAccountInfo<Auth extends SignedOutAccountAuth> {
  auth: Auth;
  /** @deprecated Legacy GitHub field; read `auth.selected_account`. Removal in 0.19.0. */
  selected_account?: string | null;
  selected_account_signed_in?: boolean;
}

/**
 * `info` with a signed-out choice gated: no `selected_account` anywhere, and the login in
 * `auth.unavailable_account`. Idempotent, so already-gated info passes through unchanged.
 */
export function withSignedOutAccountGated<
  Auth extends SignedOutAccountAuth,
  Info extends SignedOutAccountInfo<Auth>,
>(info: Info): Info {
  const { auth } = info;
  const signedOut =
    auth.selected_account_signed_in === false || info.selected_account_signed_in === false;
  if (!signedOut) return info;
  const login = auth.unavailable_account ?? auth.selected_account ?? info.selected_account ?? null;
  return {
    ...info,
    ...(info.selected_account !== undefined ? { selected_account: null } : {}),
    auth: {
      ...auth,
      selected_account: null,
      selected_account_signed_in: false,
      unavailable_account: login,
    },
  };
}
