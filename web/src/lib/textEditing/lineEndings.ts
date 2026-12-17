/** The document text for raw file content, with every line break as "\n". */
export function documentTextOf(raw: string): string {
  return raw.replace(/\r\n?/g, "\n");
}

/** The line break a saved file uses: "\r\n" when most of the file's breaks are, as Monaco picks. */
export function preferredLineBreak(raw: string): "\n" | "\r\n" {
  let crlf = 0;
  let other = 0;
  for (let index = 0; index < raw.length; index += 1) {
    const code = raw.charCodeAt(index);
    if (code === 13 && raw.charCodeAt(index + 1) === 10) {
      crlf += 1;
      index += 1;
    } else if (code === 10 || code === 13) {
      other += 1;
    }
  }
  return crlf > other ? "\r\n" : "\n";
}
