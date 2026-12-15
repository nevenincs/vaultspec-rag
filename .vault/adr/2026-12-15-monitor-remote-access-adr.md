---
tags:
  - "#adr"
  - "#monitor-remote-access"
date: '2026-12-15'
related:
  - "[[2026-10-04-monitor-access-adr]]"
  - "[[2026-10-04-monitor-capability-adr]]"
  - "[[2026-09-30-monitor-browser-adr]]"
  - "[[2026-10-02-monitor-lifecycle-adr]]"
  - "[[2026-09-30-monitor-tooling-adr]]"
  - "[[2026-10-02-monitor-delivery-adr]]"
  - "[[2026-10-04-monitor-access-reference]]"
  - "[[2026-10-04-monitor-capability-reference]]"
  - "[[2026-10-04-loopback-http-security-adr]]"
supersedes:
  - '2026-10-04-monitor-access-adr'
modified: '2026-12-15'
body_schema: 'body-v2'
body_hash: 'sha256:a10167bf40ba9112208ad7b36f8f025ec903c79971fe01cf8d199590e2e94c8c'
---

# `monitor-remote-access` adr: `Admit monitor callers by capability on every interface` | (**status:** `accepted`)

## Problem Statement

`2026-10-04-monitor-access-adr` confined the monitor to loopback listeners and loopback socket peers, so it cannot be reached from another device on the operator's LAN or Tailnet. The user requires that reach. Since that ruling, `2026-10-04-monitor-capability-adr` made a per-incarnation capability the credential for every bridge call. Loopback confinement is therefore no longer what keeps unauthorized callers out of the service.

## Considerations

- The user's 2026-12-15 direction, quoted: "Re frontend 0.0.0.0 - yes, remote access is deliberate. We already associate the frontend with an access token so there is no security implication. Tailscale compatibility and LAN access is deliberate decision."
- The capability is minted per monitor incarnation from the platform CSPRNG, compared in constant time, and checked before the request body, service discovery, the backend credential or any owner subprocess is touched (`src/monitor/server/local-service.ts:66`, `src/monitor/server/local-service.ts:1001`).
- The listener host and Host acceptance come from the root manifest, shared by the compiled server and Vite (`package.json:11`, `vite.config.ts:9`, `src/monitor/server/standalone.ts:87`).
- Admission is enforced in two places. The shared middleware covers the bridge routes, and an upgrade listener covers the Vite development server's WebSocket. The compiled server registers no upgrade listener (`src/monitor/server/vite-plugin.ts:20`).

## Considered options

- Bind every interface, accept any Host, refuse a mismatched Origin, and admit bridge calls and WebSocket upgrades by the capability alone. Chosen: it gives LAN and Tailnet reach and keeps one credential at one gate.
- Keep loopback confinement and reach the monitor through an authenticated tunnel. Rejected: the user rules out tunnel-only remote use, and the tunnel adds no authority beyond the capability.
- Admit by Tailnet address ranges or Tailscale identity headers. Rejected: reachability and caller-supplied headers do not identify the owner. The capability does.
- Add a login or session layer for remote callers. Rejected: the capability already authenticates the owner with no prompt, and a second credential lifecycle has no driver.

## Constraints

Authorization: the user's 2026-12-15 direction quoted above. This record supersedes `2026-10-04-monitor-access-adr` in full. It reverses the loopback binding, loopback peer and loopback authority commitments of `2026-09-30-monitor-browser-adr`, `2026-09-30-monitor-tooling-adr`, `2026-10-02-monitor-delivery-adr`, `2026-10-02-monitor-lifecycle-adr` and `2026-10-04-monitor-capability-adr`. Their other commitments remain in force.

The packaged, managed, Vite dev and Vite preview listeners bind the wildcard address declared in the root manifest and accept any Host. Neither the peer address nor the Host name grants or denies access, and forwarded or Tailscale identity headers are ignored.

A request whose Origin names a different host than its Host is refused with 403 before any other check. A request without an Origin is not refused on that ground.

Every operation under the bridge prefix, and every HTTP upgrade, requires the monitor capability as a bearer credential. A missing or wrong capability is refused, with 401 for a bridge operation and a closed socket for an upgrade, before the request body, the route, service discovery, the backend credential or any owner subprocess is touched. The capability remains the only caller credential, and the backend service token is never accepted in its place. Its minting, delivery, storage and redaction stay as `2026-10-04-monitor-capability-adr` rules.

Page assets and build metadata carry no service state. They are served to any peer whose Origin matches, because the page must load before it can read the capability from its address.

The service daemon's own HTTP ingress is outside this ruling. It stays loopback-bound with the Host and Origin rules of `2026-10-04-loopback-http-security-adr`, and the bridge reaches it at the loopback address.

The access link keeps naming the loopback address and the actual port. A remote operator substitutes an address or name that reaches the machine and keeps the port and the fragment.

## Implementation

We will keep the wildcard bind and Host acceptance in the root manifest, admit by Origin match and the capability in the shared bridge module, and refuse upgrades that lack either. The tests that asserted loopback confinement are rewritten to assert this contract against the real bridge, the real Vite servers and the compiled monitor. Each refusal is a guard proved in both directions. This bounded direct work needs no plan.

A browser page cannot attach the capability to a WebSocket upgrade, so the development server's live reload no longer connects. That is an accepted cost of the upgrade gate, not a commitment. A capability-carrying live-reload transport may replace it within these constraints.

## Rationale

The capability already stands between every caller and the service's authority: it was introduced because loopback reachability could not tell the owner from another account. With it in place, loopback confinement only withholds reach that the user requires. Gating upgrades as well leaves no unauthenticated path from a remote peer into a live server channel. The Origin check stays because the wildcard listener accepts any Host, and a page from another origin must not drive an owner's browser into the bridge.

## Consequences

LAN and Tailnet devices can operate the monitor with the access link, and an SSH tunnel is no longer needed. Anyone holding the link from any reachable network can operate the service, so the link must be guarded like the service token. Restarting the monitor rotates it. The monitor is exposed to every network the machine joins, which widens the denial-of-service and fingerprinting surface of its unauthenticated asset routes. Development live reload is lost under the upgrade gate. Reconsider if the monitor gains destructive operations that need a second factor, if it runs on shared multi-user hosts, or if it must be reachable from untrusted networks.
