/** A host Chrome attach socket for tests: records what the pane sends and plays the host's side. */
export class FakeChromeWebSocket {
  static readonly OPEN = 1;
  static instances: FakeChromeWebSocket[] = [];
  readyState = FakeChromeWebSocket.OPEN;
  binaryType = "blob";
  sent: Record<string, unknown>[] = [];
  readonly url: string;
  private listeners = new Map<string, ((event: unknown) => void)[]>();

  constructor(url: string) {
    this.url = url;
    FakeChromeWebSocket.instances.push(this);
  }

  addEventListener(type: string, listener: (event: unknown) => void) {
    this.listeners.set(type, [...(this.listeners.get(type) ?? []), listener]);
  }

  send(data: string) {
    this.sent.push(JSON.parse(data));
  }

  close() {
    this.readyState = 3;
  }

  receive(data: unknown) {
    for (const listener of this.listeners.get("message") ?? []) listener({ data });
  }

  receiveJson(message: unknown) {
    this.receive(JSON.stringify(message));
  }

  closed(code: number) {
    for (const listener of this.listeners.get("close") ?? []) listener({ code });
  }

  drop(code: number) {
    this.readyState = 3;
    for (const listener of this.listeners.get("close") ?? []) listener({ code });
  }

  sentOfType(type: string) {
    return this.sent.filter((message) => message.type === type);
  }
}
