import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

const HOP_BY_HOP_HEADERS = new Set([
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
  "host",
  "content-length",
]);

/**
 * Authenticated proxy bridge to ClickStack / HyperDX API & MCP Server (Staging only).
 *
 * Active ONLY when CLICKSTACK_INTERNAL_URL is set (e.g. http://clickstack-app.clickstack.svc.cluster.local:3000)
 * and requires an explicit Authorization header (Bearer <HyperDX Personal API Access Key>).
 *
 * Allows external AI agents to connect either via:
 *   - https://clickstack.ai-staging.chat/api/mcp
 *   - https://status.ai-staging.chat/api/clickstack/mcp (zero-DNS fallback)
 */
async function proxyToClickStack(request, context) {
  const internalBase = (process.env.CLICKSTACK_INTERNAL_URL || "").trim().replace(/\/$/, "");
  if (!internalBase) {
    return NextResponse.json(
      { error: "ClickStack bridge is not enabled in this environment." },
      { status: 404 }
    );
  }

  const authHeader = request.headers.get("authorization");
  if (!authHeader || !authHeader.trim()) {
    return NextResponse.json(
      { error: "Missing Authorization header (Bearer <HyperDX Personal API Access Key>)." },
      { status: 401 }
    );
  }

  const resolvedParams = await context.params;
  const pathSegments = Array.isArray(resolvedParams?.path) ? resolvedParams.path : [];
  const subPath = pathSegments.join("/");
  const incomingUrl = new URL(request.url);
  const targetUrl = `${internalBase}/api/${subPath}${incomingUrl.search}`;

  const outboundHeaders = new Headers();
  for (const [key, val] of request.headers.entries()) {
    if (!HOP_BY_HOP_HEADERS.has(key.toLowerCase())) {
      outboundHeaders.set(key, val);
    }
  }

  const method = request.method.toUpperCase();
  const hasBody = method !== "GET" && method !== "HEAD";

  try {
    const upstreamRes = await fetch(targetUrl, {
      method,
      headers: outboundHeaders,
      body: hasBody ? request.body : undefined,
      duplex: hasBody ? "half" : undefined,
      cache: "no-store",
    });

    const responseHeaders = new Headers();
    for (const [key, val] of upstreamRes.headers.entries()) {
      if (!HOP_BY_HOP_HEADERS.has(key.toLowerCase())) {
        responseHeaders.set(key, val);
      }
    }

    return new Response(upstreamRes.body, {
      status: upstreamRes.status,
      statusText: upstreamRes.statusText,
      headers: responseHeaders,
    });
  } catch (err) {
    return NextResponse.json(
      { error: `Failed to reach internal ClickStack service: ${err.message}` },
      { status: 502 }
    );
  }
}

export async function GET(request, context) {
  return proxyToClickStack(request, context);
}

export async function POST(request, context) {
  return proxyToClickStack(request, context);
}

export async function PUT(request, context) {
  return proxyToClickStack(request, context);
}

export async function PATCH(request, context) {
  return proxyToClickStack(request, context);
}

export async function DELETE(request, context) {
  return proxyToClickStack(request, context);
}

export async function OPTIONS(request, context) {
  return proxyToClickStack(request, context);
}
