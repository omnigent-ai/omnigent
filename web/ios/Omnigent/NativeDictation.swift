import AVFoundation
import Speech

@MainActor
final class NativeDictation {
  struct Event: Encodable, Equatable {
    var id: String
    var type: String
    var text: String?
    var code: String?
  }

  private struct Failure: Error {
    let code: String
  }

  static var isAvailable: Bool { SpeechTranscriber.isAvailable }

  private let emit: (Event) -> Void
  private var takeID: String?
  private var stopping = false
  private var analyzer: SpeechAnalyzer?
  private var input: AsyncStream<AnalyzerInput>.Continuation?
  private var engine: AVAudioEngine?
  private var results: Task<Void, Never>?
  private var previousAudioSession:
    (
      category: AVAudioSession.Category, mode: AVAudioSession.Mode,
      options: AVAudioSession.CategoryOptions
    )?

  init(emit: @escaping (Event) -> Void) {
    self.emit = emit
  }

  func start(id: String, language: String) {
    guard takeID == nil else {
      emit(Event(id: id, type: "error", code: "busy"))
      return
    }
    takeID = id
    Task { await begin(id: id, language: language) }
  }

  func stop(id: String) {
    guard takeID == id, !stopping, let analyzer else { return }
    stopping = true
    stopCapture()
    Task {
      do {
        try await analyzer.finalizeAndFinishThroughEndOfInput()
        await results?.value
      } catch {
        fail(id: id, error)
        return
      }
      guard takeID == id else { return }
      release()
      emit(Event(id: id, type: "stopped"))
    }
  }

  func cancel(id: String? = nil) {
    guard let current = takeID, id == nil || id == current else { return }
    let analyzer = self.analyzer
    release()
    if let analyzer { Task { await analyzer.cancelAndFinishNow() } }
  }

  func stopCurrent() {
    if let takeID { stop(id: takeID) }
  }

  private func begin(id: String, language: String) async {
    do {
      guard Self.isAvailable else { throw Failure(code: "unsupported") }
      guard await AVAudioApplication.requestRecordPermission() else {
        throw Failure(code: "not-allowed")
      }
      let requested = language.isEmpty ? Locale.current : Locale(identifier: language)
      guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: requested) else {
        throw Failure(code: "unsupported")
      }
      let transcriber = SpeechTranscriber(
        locale: locale, transcriptionOptions: [], reportingOptions: [.volatileResults],
        attributeOptions: [])
      if let installation = try await AssetInventory.assetInstallationRequest(supporting: [
        transcriber
      ]) {
        try await installation.downloadAndInstall()
      }
      guard
        let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber])
      else { throw Failure(code: "unsupported") }
      let analyzer = SpeechAnalyzer(modules: [transcriber], options: nil)
      let (stream, input) = AsyncStream<AnalyzerInput>.makeStream()
      try await analyzer.start(inputSequence: stream)
      guard takeID == id else {
        await analyzer.cancelAndFinishNow()
        return
      }
      self.analyzer = analyzer
      self.input = input
      results = Task { [weak self] in
        do {
          for try await result in transcriber.results {
            let text = String(result.text.characters)
            self?.emit(Event(id: id, type: result.isFinal ? "final" : "partial", text: text))
          }
        } catch {
          self?.fail(id: id, error)
        }
      }
      try startCapture(into: input, format: format)
      emit(Event(id: id, type: "started"))
    } catch {
      fail(id: id, error)
    }
  }

  private func startCapture(
    into input: AsyncStream<AnalyzerInput>.Continuation, format: AVAudioFormat
  ) throws {
    let session = AVAudioSession.sharedInstance()
    previousAudioSession = (session.category, session.mode, session.categoryOptions)
    try session.setCategory(.playAndRecord, mode: .spokenAudio, options: [.defaultToSpeaker])
    try session.setActive(true)
    let engine = AVAudioEngine()
    self.engine = engine
    let microphone = engine.inputNode
    let microphoneFormat = microphone.outputFormat(forBus: 0)
    guard let converter = AVAudioConverter(from: microphoneFormat, to: format) else {
      throw Failure(code: "failed")
    }
    microphone.installTap(
      onBus: 0, bufferSize: 4096, format: microphoneFormat,
      block: Self.tapBlock(converter: converter, format: format, input: input))
    engine.prepare()
    try engine.start()
  }

  nonisolated private static func tapBlock(
    converter: AVAudioConverter, format: AVAudioFormat,
    input: AsyncStream<AnalyzerInput>.Continuation
  ) -> AVAudioNodeTapBlock {
    converter.primeMethod = .none
    return { buffer, _ in
      let ratio = format.sampleRate / buffer.format.sampleRate
      let capacity = AVAudioFrameCount((Double(buffer.frameLength) * ratio).rounded(.up))
      guard let converted = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else {
        return
      }
      var consumed = false
      var error: NSError?
      let status = converter.convert(to: converted, error: &error) { _, inputStatus in
        if consumed {
          inputStatus.pointee = .noDataNow
          return nil
        }
        consumed = true
        inputStatus.pointee = .haveData
        return buffer
      }
      if status != .error { input.yield(AnalyzerInput(buffer: converted)) }
    }
  }

  private func stopCapture() {
    if let engine {
      engine.stop()
      engine.inputNode.removeTap(onBus: 0)
    }
    engine = nil
    input?.finish()
    input = nil
    if let previous = previousAudioSession {
      previousAudioSession = nil
      let session = AVAudioSession.sharedInstance()
      try? session.setActive(false, options: .notifyOthersOnDeactivation)
      try? session.setCategory(previous.category, mode: previous.mode, options: previous.options)
    }
  }

  private func release() {
    stopCapture()
    results?.cancel()
    results = nil
    analyzer = nil
    takeID = nil
    stopping = false
  }

  private func fail(id: String, _ error: Error) {
    guard takeID == id else { return }
    let analyzer = self.analyzer
    release()
    if let analyzer { Task { await analyzer.cancelAndFinishNow() } }
    emit(Event(id: id, type: "error", code: (error as? Failure)?.code ?? "failed"))
  }
}
