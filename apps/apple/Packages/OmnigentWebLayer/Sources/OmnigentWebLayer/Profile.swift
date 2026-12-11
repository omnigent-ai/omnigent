extension UInt8 {
  /// Two lowercase hex digits.
  nonisolated var hexByte: String {
    let digits = String(self, radix: 16)
    return digits.count == 1 ? "0" + digits : digits
  }
}
