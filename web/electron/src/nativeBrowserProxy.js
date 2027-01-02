// The CEF network service uses this proxy for every request, including workers and redirects.
// Connecting to the inspected address keeps a second DNS lookup out of the connect path.
const http = require("node:http");
const net = require("node:net");
const { randomBytes } = require("node:crypto");
const {
  checkAgentNavigation,
  isAgentConnectionAllowed,
  isDirectOnly,
} = require("./browserUrlPolicy");

async function publicEndpoint(url, network) {
  const hostname = url.hostname.replace(/^\[|\]$/g, "");
  let addresses = net.isIP(hostname) ? [hostname] : [];
  const verdict = await checkAgentNavigation(url.href, {
    resolveHost: async () => {
      const { endpoints } = await network.resolveHost(hostname);
      addresses = endpoints.map((endpoint) => endpoint.address);
      return addresses;
    },
  });
  if (!verdict.ok || !isDirectOnly(await network.resolveProxy(url.href)))
    throw Error("Destination refused");
  const address = addresses.find((ip) => net.isIP(ip) === 4) ?? addresses[0];
  if (!net.isIP(address) || !isAgentConnectionAllowed(url.href, address).ok)
    throw Error("Destination refused");
  return address;
}

function forwardedHeaders(headers) {
  const result = { ...headers };
  const hopHeaders = String(headers.connection ?? "")
    .toLowerCase()
    .split(",")
    .map((key) => key.trim());
  for (const key of [
    ...hopHeaders,
    "connection",
    "proxy-connection",
    "keep-alive",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "proxy-authorization",
    "proxy-authenticate",
  ])
    delete result[key];
  return result;
}

function startNativeBrowserProxy(network) {
  const password = randomBytes(32).toString("hex");
  const authorization = "Basic " + Buffer.from("owl:" + password).toString("base64");
  const challenge = { "proxy-authenticate": 'Basic realm="Omnigent Browser"' };
  const sockets = new Set();
  const server = http.createServer(async (request, response) => {
    if (request.headers["proxy-authorization"] !== authorization) {
      response.writeHead(407, challenge).end();
      return;
    }
    try {
      const url = new URL(request.url);
      if (url.protocol !== "http:" || url.username || url.password)
        throw Error("Invalid proxy request");
      const address = await publicEndpoint(url, network);
      if (response.destroyed) return;
      const headers = forwardedHeaders(request.headers);
      headers.host = url.host;
      const upstream = http.request(
        {
          host: address,
          port: url.port || 80,
          method: request.method,
          path: url.pathname + url.search,
          headers,
          agent: false,
        },
        (reply) => {
          response.writeHead(reply.statusCode, forwardedHeaders(reply.headers));
          reply.on("error", () => response.destroy());
          reply.pipe(response);
        },
      );
      response.on("close", () => upstream.destroy());
      upstream.on("error", () => {
        if (!response.headersSent) response.writeHead(502);
        response.end();
      });
      request.pipe(upstream);
    } catch {
      response.writeHead(403).end();
    }
  });
  server.on("connection", (socket) => {
    sockets.add(socket);
    socket.on("close", () => sockets.delete(socket));
    socket.on("error", () => socket.destroy());
  });
  server.on("connect", async (request, client, head) => {
    if (request.headers["proxy-authorization"] !== authorization) {
      client.end(
        'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="Omnigent Browser"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n',
      );
      return;
    }
    try {
      const target = new URL("https://" + request.url);
      if (
        target.pathname !== "/" ||
        target.search ||
        target.hash ||
        target.username ||
        target.password
      )
        throw Error("Invalid CONNECT authority");
      const address = await publicEndpoint(target, network);
      if (client.destroyed) return;
      const upstream = net.connect({ host: address, port: Number(target.port || 443) });
      client.once("close", () => upstream.destroy());
      upstream.once("error", () => client.destroy());
      upstream.once("connect", () => {
        client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
        if (head.length) upstream.write(head);
        client.pipe(upstream).pipe(client);
      });
      upstream.on("close", () => client.destroy());
    } catch {
      client.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
    }
  });
  return new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () =>
      resolve({
        port: server.address().port,
        password,
        close() {
          server.close();
          for (const socket of sockets) socket.destroy();
        },
      }),
    );
  });
}

module.exports = { publicEndpoint, startNativeBrowserProxy };
