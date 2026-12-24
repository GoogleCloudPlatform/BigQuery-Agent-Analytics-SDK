export class App {
  ontoolresult: ((result: unknown) => void) | undefined;

  constructor(_options: unknown) {
    (globalThis as { __mountedApp?: App }).__mountedApp = this;
  }

  async connect(): Promise<void> {}

  async callServerTool(request: unknown): Promise<unknown> {
    const handler = (globalThis as { __callServerTool?: (request: unknown) => unknown }).__callServerTool;
    if (!handler) throw new Error("unexpected server tool call");
    return handler(request);
  }
}
