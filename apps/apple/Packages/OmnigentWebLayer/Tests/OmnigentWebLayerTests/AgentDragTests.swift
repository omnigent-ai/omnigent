import CoreGraphics
import Foundation
import OWLProtocol
import Testing

@testable import OmnigentWebLayer

@MainActor
struct AgentDragTests {
  @Test func agentDragAcceptsOnlyTheRequestingViewsInPageTransfer() throws {
    let fixture = ProtocolFixture()
    let capture = AgentDragCapture()
    fixture.webView.agentDragCapture = capture
    let event =
      #"{"data":{"items":[{"mimeType":"text/plain","data":"sample"}],"dragOperationsMask":1}}"#
    try fixture.receive(.agentDragIntercepted, WireEncoder().string(.JSON, event))
    let accepted = try #require(try capture.data())
    #expect((accepted.fields["items"] as? [[String: String]])?.first?["data"] == "sample")
    fixture.webView.agentDragCapture = nil
    try fixture.receive(.agentDragIntercepted, WireEncoder().string(.JSON, ""))
    #expect(capture.event == event)
    for blocked in ["", "{}", #"{"data":{"items":[],"dragOperationsMask":1,"files":["sample"]}}"#] {
      capture.event = blocked
      #expect(throws: WebLayerError.self) { _ = try capture.data() }
    }
  }

  @Test func oldHostRefusesAgentDragBeforePressingAPointer() async throws {
    let fixture = ProtocolFixture()
    fixture.session.hostMinor = UInt64(OWL_PROTOCOL_MINOR_AGENT_DRAG) - 1
    await #expect(throws: WebLayerError.self) {
      _ = try await fixture.webView.agentDrag(from: .zero, to: .zero) { .zero }
    }
    #expect(fixture.sent.isEmpty)
  }

}
