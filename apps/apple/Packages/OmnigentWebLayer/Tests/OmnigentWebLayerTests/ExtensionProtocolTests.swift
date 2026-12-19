import Foundation
import OWLProtocol
import Testing

@testable import OmnigentWebLayer

/// Protocol 1.7: the extension folders the host loads at start-up.
@MainActor
@Suite("Protocol 1.7 extensions")
struct ExtensionProtocolTests {
  @Test func numberingIsStable() {
    #expect(OWL_PROTOCOL_MINOR_EXTENSIONS == 7)
    #expect(OWLField.extensionPaths.rawValue == 131)
  }

  @Test func helloAckNamesExtensionFoldersOnlyForA17Host() throws {
    var configuration = SessionConfiguration(
      hostAppURL: URL(fileURLWithPath: "/nonexistent/Omnigent Web Host.app"),
      rootCacheURL: FileManager.default.temporaryDirectory)
    configuration.extensionDirectories = [
      URL(fileURLWithPath: "/tmp/Extensions/one", isDirectory: true),
      URL(fileURLWithPath: "/tmp/Extensions/two", isDirectory: true),
    ]
    let fixture = ProtocolFixture(configuration: configuration)
    #expect(fixture.session.supportsExtensions)
    let ack = try WireDecoder(fixture.session.helloAck().bytes)
    #expect(ack.string(.extensionPaths) == #"["/tmp/Extensions/one","/tmp/Extensions/two"]"#)

    // A restart picks up a new list.
    fixture.session.extensionDirectories = []
    #expect(try WireDecoder(fixture.session.helloAck().bytes).string(.extensionPaths) == nil)

    fixture.session.extensionDirectories = configuration.extensionDirectories
    fixture.session.hostMinor = UInt64(OWL_PROTOCOL_MINOR_EXTENSIONS) - 1
    #expect(!fixture.session.supportsExtensions)
    #expect(try WireDecoder(fixture.session.helloAck().bytes).string(.extensionPaths) == nil)
  }
}
