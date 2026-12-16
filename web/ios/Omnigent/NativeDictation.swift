import AVFoundation
import Speech

/// Composer dictation with `SpeechTranscriber`, a newer on-device model than the
/// one WebKit's speech recognition uses. The page drives one take at a time over
/// the bridge; every event carries the page's take id.
@MainActor
final class NativeDictation {
  struct Event: Encodable, Equatable {
    var id: String
    /// "started", "partial", "final", "stopped" (after a stop), or "error".
    var type: String
    var text: String?
    /// For errors: "busy", "not-allowed", "unsupported", or "failed".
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
  private var captureObservers: [NSObjectProtocol] = []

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

  /// Finalizes what was heard, sends the last finals, then "stopped".
  func stop(id: String) {
    guard takeID == id, !stopping else { return }
    // Still starting (e.g. downloading the model): nothing was heard yet.
    guard let analyzer else {
      cancel(id: id)
      emit(Event(id: id, type: "error", code: "failed"))
      return
    }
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

  /// Ends the current take (or only take `id`) without sending anything more.
  func cancel(id: String? = nil) {
    guard let current = takeID, id == nil || id == current else { return }
    let analyzer = self.analyzer
    release()
    if let analyzer { Task { await analyzer.cancelAndFinishNow() } }
  }

  /// Stops the current take, if any, as the page would.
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
    // A call, Siri, or a route change stops the engine; end the take with what was heard.
    let center = NotificationCenter.default
    captureObservers = [
      AVAudioSession.interruptionNotification, AVAudioSession.mediaServicesWereResetNotification,
      .AVAudioEngineConfigurationChange,
    ].map { name in
      center.addObserver(forName: name, object: nil, queue: .main) { [weak self] note in
        let interruption = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
        guard interruption == nil || interruption == AVAudioSession.InterruptionType.began.rawValue
        else { return }
        MainActor.assumeIsolated { self?.stopCurrent() }
      }
    }
  }

  /// Built outside the main actor: the engine calls it on its audio thread.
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
    for observer in captureObservers { NotificationCenter.default.removeObserver(observer) }
    captureObservers = []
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
