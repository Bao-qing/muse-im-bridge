// Cloudflare Worker relay for Muse IM Bridge (HTTPS + WSS)
//
// Default host allowlist covers Muse, Telegram, QQ Official, and WeChat iLink.
// Extend EXTRA_ALLOWED_HOSTS (comma-separated hosts or leading-dot suffixes)
// via Worker environment variables if you need additional upstream hosts.
const DEFAULT_ALLOWED_HOSTS = [
  'muse.ai',
  'auth.muse.ai',
  '.metaaivm.com',
  'api.telegram.org',
  'api.sgroup.qq.com',
  'bots.qq.com',
  '.weixin.qq.com',
  'multimedia.nt.qq.com.cn',
]

function getAllowedHosts() {
  const extra =
    typeof EXTRA_ALLOWED_HOSTS === 'string' && EXTRA_ALLOWED_HOSTS.trim()
      ? EXTRA_ALLOWED_HOSTS.split(',').map(s => s.trim().toLowerCase()).filter(Boolean)
      : []
  return DEFAULT_ALLOWED_HOSTS.concat(extra)
}

function isAllowedHost(hostname, workerHostname) {
  const host = (hostname || '').toLowerCase()
  if (!host || host === (workerHostname || '').toLowerCase()) {
    return false
  }
  for (const rule of getAllowedHosts()) {
    if (rule.startsWith('.')) {
      if (host.endsWith(rule) && host.length > rule.length) return true
    } else if (host === rule) {
      return true
    }
  }
  return false
}

function safeClose(ws, code, reason) {
  try {
    if (code === 1000 || (typeof code === 'number' && code >= 3000 && code <= 4999)) {
      ws.close(code, reason || '')
    } else {
      ws.close()
    }
  } catch (e) {}
}

function rewriteSetCookie(cookieLine, targetScheme, targetHost) {
  // Strip Domain attribute so the client's CookieJar stores it under the Worker origin,
  // and scope Path under /{scheme}/{host}/ when Path is root or missing.
  const parts = cookieLine.split(';').map(p => p.trim()).filter(Boolean)
  if (!parts.length) return cookieLine
  const out = [parts[0]]
  let hasPath = false
  for (let i = 1; i < parts.length; i++) {
    const part = parts[i]
    const lower = part.toLowerCase()
    if (lower.startsWith('domain=')) {
      continue
    }
    if (lower.startsWith('path=')) {
      hasPath = true
      const rawPath = part.slice(5).trim() || '/'
      const normalized = rawPath.startsWith('/') ? rawPath : '/' + rawPath
      out.push(`Path=/${targetScheme}/${targetHost}${normalized === '/' ? '/' : normalized}`)
      continue
    }
    out.push(part)
  }
  if (!hasPath) {
    out.push(`Path=/${targetScheme}/${targetHost}/`)
  }
  return out.join('; ')
}

function buildRelayedHeaders(upstreamHeaders, workerOrigin, workerHostname, targetUrlObj) {
  const headers = new Headers(upstreamHeaders)

  // Rewrite 3xx Location back through the Worker relay if target host is allowed.
  const location = headers.get('location')
  if (location) {
    try {
      const resolved = new URL(location, targetUrlObj)
      const scheme = resolved.protocol.replace(':', '')
      if ((scheme === 'https' || scheme === 'http') && isAllowedHost(resolved.hostname, workerHostname)) {
        const hostPort = resolved.port ? `${resolved.hostname}:${resolved.port}` : resolved.hostname
        headers.set('location', `${workerOrigin}/${scheme}/${hostPort}${resolved.pathname}${resolved.search}${resolved.hash}`)
      }
    } catch (e) {}
  }

  // Rewrite Set-Cookie headers so auth flows retain cookies across Worker requests.
  if (typeof upstreamHeaders.getSetCookie === 'function') {
    const cookies = upstreamHeaders.getSetCookie()
    if (cookies.length) {
      headers.delete('set-cookie')
      const scheme = targetUrlObj.protocol.replace(':', '')
      const hostPort = targetUrlObj.port ? `${targetUrlObj.hostname}:${targetUrlObj.port}` : targetUrlObj.hostname
      for (const line of cookies) {
        headers.append('set-cookie', rewriteSetCookie(line, scheme, hostPort))
      }
    }
  }

  return headers
}

// 监听所有请求
addEventListener('fetch', event => {
  event.respondWith(handleRequest(event.request))
})

async function handleRequest(request) {
  // 解析请求的 URL
  const url = new URL(request.url)
  const path = url.pathname   // 例如 /https/api.demo.com/path

  // 使用正则提取协议（https 或 wss，以及按需 http/ws）和后续路径
  // 格式：/协议/域名+路径
  const match = path.match(/^\/(https?|wss?)\/(.+)$/)
  if (!match) {
    return new Response('Invalid path format. Expected: /{protocol}/{host}/{path}', {
      status: 400
    })
  }

  const protocol = match[1]          // 如 "https"、"http"、"wss" 或 "ws"
  const rest = match[2].replace(/^\/+/, '')
  if (!rest) {
    return new Response('Invalid target URL', { status: 400 })
  }

  // 默认仅允许加密协议（https / wss），避免明文代理滥用
  const allowInsecure = typeof ALLOW_INSECURE_HTTP === 'string' && ALLOW_INSECURE_HTTP === 'true'
  if (!allowInsecure && (protocol === 'http' || protocol === 'ws')) {
    return new Response('Plaintext protocol is disabled', { status: 403 })
  }

  // WebSocket 请求走中继逻辑
  if (protocol === 'ws' || protocol === 'wss') {
    return handleWebSocket(request, protocol, rest, url)
  }

  // 构建并校验目标 URL：协议 + 域名路径 + 原始查询参数
  let targetUrlObj
  try {
    targetUrlObj = new URL(`${protocol}://${rest}${url.search}`)
  } catch (e) {
    return new Response('Invalid target URL', { status: 400 })
  }

  if (!isAllowedHost(targetUrlObj.hostname, url.hostname)) {
    return new Response('Target host is not allowed', { status: 403 })
  }

  try {
    // 创建新请求，禁用自动跟随重定向以保留 302 Set-Cookie 并由 Worker 改写 Location
    const newRequest = new Request(targetUrlObj.toString(), {
      method: request.method,
      headers: request.headers,
      body: request.method === 'GET' || request.method === 'HEAD' ? undefined : request.body,
      redirect: 'manual',
    })
    const response = await fetch(newRequest)
    const relayedHeaders = buildRelayedHeaders(response.headers, url.origin, url.hostname, targetUrlObj)
    return new Response(response.body, {
      status: response.status,
      statusText: response.statusText,
      headers: relayedHeaders,
    })
  } catch (error) {
    return new Response('Proxy error: ' + error.message, {
      status: 502
    })
  }
}

async function handleWebSocket(request, protocol, rest, url) {
  if ((request.headers.get('Upgrade') || '').toLowerCase() !== 'websocket') {
    return new Response('WebSocket upgrade required', {
      status: 400
    })
  }

  // fetch 只认 http/https：ws 对应 http，wss 对应 https
  const httpScheme = protocol === 'wss' ? 'https' : 'http'
  let targetUrlObj
  try {
    targetUrlObj = new URL(`${httpScheme}://${rest}${url.search}`)
  } catch (e) {
    return new Response('Invalid target URL', { status: 400 })
  }

  if (!isAllowedHost(targetUrlObj.hostname, url.hostname)) {
    return new Response('Target host is not allowed', { status: 403 })
  }

  // 准备客户端侧的 WebSocket
  const pair = new WebSocketPair()
  const client = pair[0]
  const server = pair[1]
  server.accept()

  // 透传原始请求头（去掉由 Cloudflare 自行生成的几个），向目标发起握手
  const headers = new Headers(request.headers)
  headers.delete('host')
  headers.delete('connection')
  headers.delete('sec-websocket-key')
  headers.delete('sec-websocket-version')
  headers.set('Upgrade', 'websocket')

  let upstreamResp
  try {
    upstreamResp = await fetch(targetUrlObj.toString(), { headers })
  } catch (error) {
    safeClose(server, 1011, 'upstream connect failed')
    return new Response('Proxy error: ' + error.message, {
      status: 502
    })
  }
  const upstream = upstreamResp.webSocket
  if (!upstream) {
    safeClose(server, 1011, 'upstream refused websocket')
    const status =
      typeof upstreamResp.status === 'number' && upstreamResp.status >= 200 && upstreamResp.status <= 599
        ? upstreamResp.status
        : 502
    return new Response(upstreamResp.body || 'Upstream did not accept WebSocket', {
      status
    })
  }
  upstream.accept()

  // 双向转发消息（文本与二进制均原样透传）
  server.addEventListener('message', event => {
    try { upstream.send(event.data) } catch (e) {}
  })
  upstream.addEventListener('message', event => {
    try { server.send(event.data) } catch (e) {}
  })
  server.addEventListener('close', event => {
    safeClose(upstream, event.code, event.reason)
  })
  upstream.addEventListener('close', event => {
    safeClose(server, event.code, event.reason)
  })
  server.addEventListener('error', () => {
    safeClose(upstream, 1011)
  })
  upstream.addEventListener('error', () => {
    safeClose(server, 1011)
  })

  const responseHeaders = {}
  const chosen = upstreamResp.headers.get('Sec-WebSocket-Protocol')
  if (chosen) responseHeaders['Sec-WebSocket-Protocol'] = chosen
  return new Response(null, {
    status: 101,
    webSocket: client,
    headers: responseHeaders
  })
}
