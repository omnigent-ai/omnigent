import Foundation

enum WorkspaceRootAction: Equatable {
  case none
  case bounce(URL)
  case recover
}

enum WorkspaceURLExpander {
  /// Path the Omnigent SPA is mounted at inside a Databricks workspace. Matches
  /// Android and Electron's `WORKSPACE_UI_PATH`.
  static let workspaceUIPath = "/omnigent"

  static func expandIfNeeded(
    _ url: URL,
    session: URLSession = SameOriginRedirectHandler.session
  ) async -> URL {
    // Apps share the workspace's server header but serve their UI at the root.
    guard url.scheme?.lowercased() == "https", isBareRoot(url),
      ServerAuthentication(host: url.host) != .databricksApp,
      let origin = originURL(for: url)
    else {
      return url
    }

    var request = URLRequest(url: origin)
    request.httpMethod = "HEAD"
    request.cachePolicy = .reloadIgnoringLocalCacheData
    request.timeoutInterval = 8

    do {
      let (_, response) = try await session.data(for: request)
      guard let http = response as? HTTPURLResponse else { return url }
      // Defense in depth: only trust responses that came from the approved
      // origin. The consent alert promises the app will only talk to the host
      // the user approved, so a response that landed on a different origin
      // (e.g. via a cross-origin redirect) must be rejected even if the
      // redirect delegate is bypassed (such as when a caller supplies a bare
      // session without a redirect policy).
      guard let responseURL = http.url, let responseOrigin = originURL(for: responseURL),
        responseOrigin == origin
      else {
        return url
      }
      guard (http.value(forHTTPHeaderField: "server") ?? "").lowercased() == "databricks" else {
        return url
      }
      return mounted(url) ?? url
    } catch {
      return url
    }
  }

  /// The SPA-mount URL for a **bare** Databricks workspace root, or nil for
  /// anything else — a non-workspace host, or a URL that already carries a path (a
  /// deliberate deep link we must not override).
  ///
  /// A bare workspace root shows the Databricks landing page, not Omnigent, so the
  /// shell rewrites it. Matched by domain with no probe, mirroring Android's
  /// `databricksWorkspaceUiUrl`; query and fragment survive because `?o=<org>`
  /// selects which workspace the request lands in.
  static func workspaceUIURL(forBareRoot url: URL) -> URL? {
    guard let scheme = url.scheme?.lowercased(), scheme == "https" || scheme == "http",
      ServerAuthentication(host: url.host) == .databricksWorkspace, isBareRoot(url)
    else {
      return nil
    }
    return mounted(url)
  }

  /// Classify a root landing without spending the caller's bounce budget.
  static func rootAction(for url: URL, pinnedOrigin: String?, bounceSpent: Bool)
    -> WorkspaceRootAction
  {
    guard let pinnedOrigin, url.omnigentOrigin == pinnedOrigin,
      let target = workspaceUIURL(forBareRoot: url)
    else { return .none }
    return bounceSpent ? .recover : .bounce(target)
  }

  /// `url` with its path replaced by ``workspaceUIPath``, preserving scheme, host,
  /// port, query and fragment.
  private static func mounted(_ url: URL) -> URL? {
    guard var components = URLComponents(url: url, resolvingAgainstBaseURL: false) else {
      return nil
    }
    components.path = workspaceUIPath
    return components.url
  }

  private static func isBareRoot(_ url: URL) -> Bool {
    url.path.isEmpty || url.path == "/"
  }

  private static func originURL(for url: URL) -> URL? {
    guard let scheme = url.scheme, let host = url.host else { return nil }
    var components = URLComponents()
    components.scheme = scheme
    components.host = host
    components.port = url.port
    components.path = "/"
    return components.url
  }
}

/// URL session delegate that refuses to follow HTTP redirects whose
/// destination origin differs from the original request's origin.
///
/// `WorkspaceURLExpander.expandIfNeeded` probes a server the user just
/// consented to. Without a redirect policy, a malicious or misconfigured host
/// could answer the HEAD probe with a 3xx redirect to a different origin —
/// including a local-network service — causing the app to silently talk to a
/// host the user never approved. This delegate allows same-origin redirects
/// (e.g. path or trailing-slash normalization) but blocks anything that would
/// cross origins. `expandIfNeeded` additionally verifies `response.url` so a
/// cross-origin response is never trusted even if the caller supplies a
/// session without this delegate.
final class SameOriginRedirectHandler: NSObject, URLSessionTaskDelegate {
  static let session: URLSession = {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.timeoutIntervalForRequest = 8
    configuration.httpCookieAcceptPolicy = .never
    configuration.httpCookieStorage = nil
    return URLSession(
      configuration: configuration,
      delegate: SameOriginRedirectHandler(),
      delegateQueue: nil
    )
  }()

  func urlSession(
    _ session: URLSession,
    task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse,
    newRequest request: URLRequest,
    completionHandler: @escaping @Sendable (URLRequest?) -> Void
  ) {
    guard
      let original = task.originalRequest?.url,
      let originalOrigin = Self.originKey(for: original),
      let redirectURL = request.url,
      let redirectOrigin = Self.originKey(for: redirectURL),
      originalOrigin == redirectOrigin
    else {
      // Block the redirect; URLSession delivers the 3xx response itself as
      // the task's final response, which `expandIfNeeded` then rejects via the
      // `response.url` origin check.
      completionHandler(nil)
      return
    }
    completionHandler(request)
  }

  private static func originKey(for url: URL) -> String? {
    guard let scheme = url.scheme?.lowercased(),
      let host = url.host?.lowercased()
    else { return nil }
    return "\(scheme)://\(host)\(url.port.map { ":\($0)" } ?? "")"
  }
}
