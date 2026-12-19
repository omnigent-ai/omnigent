public import Foundation
internal import OWLProtocol

struct AgentDragData {
  let fields: [String: Any]
}

/// Captures only the active gesture's event on its own view.
final class AgentDragCapture {
  var event: String?

  func data() throws(WebLayerError) -> AgentDragData? {
    guard let event else { return nil }
    guard let object = try? JSONSerialization.jsonObject(with: Data(event.utf8)) as? [String: Any],
      let data = object["data"] as? [String: Any], data["items"] is [[String: Any]],
      data["dragOperationsMask"] is Int, (data["files"] as? [Any] ?? []).isEmpty
    else { throw .invalidArgument("This drag contains files or unreadable transfer data.") }
    return AgentDragData(fields: data)
  }
}

extension WebView {
  /// Drags inside this page and reports whether Chromium recognized an HTML drag.
  public func agentDrag(
    from start: CGPoint, to end: CGPoint, remeasure: () async throws -> CGPoint
  ) async throws(WebLayerError) -> Bool {
    guard session.hostMinor >= UInt64(OWL_PROTOCOL_MINOR_AGENT_DRAG) else {
      throw .featureBlocked(
        feature: "Drag", detail: "Update the bundled Chromium host to use drag.")
    }
    guard agentDragCapture == nil else { throw .invalidArgument("A drag is already in progress.") }
    let capture = AgentDragCapture()
    agentDragCapture = capture
    defer { agentDragCapture = nil }
    try await dragCommand("Input.setInterceptDrags", ["enabled": true])
    var point = start
    var pressed = false
    var dropped = false
    do {
      try await mouse("mouseMoved", start, held: false)
      try await mouse("mousePressed", start, held: true)
      pressed = true
      point = try await moveToDrop(from: start, to: end, remeasure: remeasure)
      let data = try capture.data()
      if let data {
        try await dragEvent("dragEnter", point, data)
        try await dragEvent("dragOver", point, data)
      }
      point = try await settleDrop(at: point, data: data, remeasure: remeasure)
      if let data {
        try await dragEvent("drop", point, data)
        dropped = true
      }
      try await mouse("mouseReleased", point, held: false)
      pressed = false
      try await dragCommand("Input.setInterceptDrags", ["enabled": false])
      return data != nil
    } catch {
      await cancelAgentDrag(capture, at: point, pressed: pressed, dropped: dropped)
      throw (error as? WebLayerError) ?? .invalidArgument(error.localizedDescription)
    }
  }

  private func cancelAgentDrag(
    _ capture: AgentDragCapture, at point: CGPoint, pressed: Bool, dropped: Bool
  ) async {
    if capture.event != nil && !dropped {
      let empty = AgentDragData(fields: ["items": [], "dragOperationsMask": 0])
      try? await dragEvent("dragCancel", point, (try? capture.data()) ?? empty)
    }
    if pressed { try? await mouse("mouseReleased", point, held: false) }
    try? await dragCommand("Input.setInterceptDrags", ["enabled": false])
  }

  private func moveToDrop(
    from start: CGPoint, to end: CGPoint, remeasure: () async throws -> CGPoint
  ) async throws -> CGPoint {
    var point = start
    var destination = end
    for step in 1...8 {
      let progress = CGFloat(step) / 8
      point = CGPoint(
        x: start.x + (destination.x - start.x) * progress,
        y: start.y + (destination.y - start.y) * progress)
      try await mouse("mouseMoved", point, held: true)
      if step == 1 { destination = try await remeasure() }
    }
    return point
  }

  private func settleDrop(
    at initial: CGPoint, data: AgentDragData?, remeasure: () async throws -> CGPoint
  ) async throws -> CGPoint {
    var point = initial
    for _ in 0..<3 {
      let destination = try await remeasure()
      if point.distance(to: destination) <= 1 { break }
      point = destination
      try await mouse("mouseMoved", point, held: true)
      if let data { try await dragEvent("dragOver", point, data) }
    }
    guard point.distance(to: try await remeasure()) <= 1 else {
      throw WebLayerError.invalidArgument("The drop target is still moving.")
    }
    return point
  }

  private func mouse(_ type: String, _ point: CGPoint, held: Bool) async throws(WebLayerError) {
    var params: [String: Any] = [
      "type": type, "x": point.x, "y": point.y,
      "button": type == "mouseMoved" && !held ? "none" : "left",
      "buttons": held ? 1 : 0,
    ]
    if type != "mouseMoved" { params["clickCount"] = 1 }
    try await dragCommand("Input.dispatchMouseEvent", params)
  }

  private func dragEvent(_ type: String, _ point: CGPoint, _ data: AgentDragData)
    async throws(WebLayerError)
  {
    try await dragCommand(
      "Input.dispatchDragEvent", ["type": type, "x": point.x, "y": point.y, "data": data.fields])
  }

  private func dragCommand(_ method: String, _ params: [String: Any]) async throws(WebLayerError) {
    guard let bytes = try? JSONSerialization.data(withJSONObject: params),
      let json = String(data: bytes, encoding: .utf8)
    else {
      throw .invalidArgument("The page returned invalid drag data.")
    }
    _ = try await callDevToolsMethod(method, paramsJSON: json)
  }
}

extension CGPoint {
  fileprivate func distance(to point: Self) -> CGFloat { hypot(x - point.x, y - point.y) }
}
