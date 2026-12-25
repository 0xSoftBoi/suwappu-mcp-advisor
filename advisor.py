#!/usr/bin/env python3
"""Suwappu hosted-MCP portfolio advisor example.

The advisory path is intentionally non-transactional. It can optionally request
read-only quotes with --quotes, but it never calls execute_swap and never calls
the managed REST execution endpoint.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import unicodedata
from typing import Any
from urllib.parse import urlsplit

import requests

MCP_PROTOCOL_VERSION = "2026-07-28"
LEGACY_MCP_PROTOCOL_VERSION = "2025-06-18"
DEFAULT_MCP_URL = "https://api.suwappu.bot/mcp"
REQUEST_TIMEOUT_SECONDS = 30
PROTOCOL_VERSION_META = "io.modelcontextprotocol/protocolVersion"
CLIENT_INFO_META = "io.modelcontextprotocol/clientInfo"
CLIENT_CAPABILITIES_META = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_META = "io.modelcontextprotocol/serverInfo"
CLIENT_INFO = {"name": "suwappu-mcp-advisor-python", "version": "2.1.0"}
ADVISOR_TOOL_ALLOWLIST = {
    "get_portfolio",
    "get_prices",
    "list_chains",
    "get_quote",
}
STABLE_SYMBOLS = {"USDC", "USDT", "DAI"}
NATIVE_SYMBOLS = {"ETH", "MATIC", "POL", "BNB", "SOL"}
NATIVE_ONLY_NOTE = (
    "get_portfolio returned native coins only. Token balances such as USDC are "
    "not included, and a chain whose balance could not be read is left out."
)


def printable(value: Any) -> Any:
    """Strip terminal controls from every string in an upstream value."""
    if isinstance(value, str):
        return "".join(
            char
            for char in value
            if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf")
        )
    if isinstance(value, list):
        return [printable(item) for item in value]
    if isinstance(value, dict):
        return {printable(key): printable(item) for key, item in value.items()}
    return value


def _decode_jsonrpc_response(response: requests.Response) -> dict[str, Any]:
    """Decode either JSON or the single-message SSE form allowed by MCP HTTP."""
    content_type = response.headers.get("content-type", "")
    if "text/event-stream" not in content_type:
        data = printable(response.json())
        if not isinstance(data, dict):
            raise RuntimeError("MCP returned a non-object JSON-RPC response")
        return data

    for block in re.split(r"\r?\n\r?\n", response.text):
        data_lines = [
            line[5:].lstrip()
            for line in block.splitlines()
            if line.startswith("data:")
        ]
        if not data_lines:
            continue
        payload = "\n".join(data_lines)
        if payload == "[DONE]":
            continue
        data = printable(json.loads(payload))
        if isinstance(data, dict):
            return data

    raise RuntimeError("MCP returned an SSE response without a JSON-RPC message")


def encode_mcp_header_value(value: str) -> str:
    """Encode a modern MCP header value using the spec's Base64 sentinel."""
    safe_ascii = all(0x20 <= ord(char) <= 0x7E for char in value)
    looks_encoded = value.startswith("=?base64?") and value.endswith("?=")
    if safe_ascii and value.strip() == value and not looks_encoded:
        return value
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return f"=?base64?{encoded}?="


def modern_request_params(params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Attach the self-describing metadata required by MCP 2026-07-28."""
    output = dict(params or {})
    existing_meta = output.get("_meta")
    meta = dict(existing_meta) if isinstance(existing_meta, dict) else {}
    meta.update(
        {
            PROTOCOL_VERSION_META: MCP_PROTOCOL_VERSION,
            CLIENT_INFO_META: CLIENT_INFO,
            CLIENT_CAPABILITIES_META: {},
        }
    )
    output["_meta"] = meta
    return output


class McpRequestError(RuntimeError):
    """Wire error that preserves enough detail for safe era negotiation."""

    def __init__(
        self,
        message: str,
        status: int,
        code: int | None = None,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.data = data


class McpClient:
    """Small Streamable HTTP client for Suwappu's hosted MCP endpoint."""

    def __init__(self, api_key: str = "", url: str | None = None):
        self.api_key = api_key
        self.url = url or os.environ.get("SUWAPPU_MCP_URL", DEFAULT_MCP_URL)
        self.request_id = 0
        self.session_id: str | None = None
        self.negotiated_protocol: str | None = None
        self.era: str | None = None

    def _headers(
        self,
        mode: str,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.api_key:
            url = urlsplit(self.url)
            if url.scheme != "https" and url.hostname not in (
                "localhost",
                "127.0.0.1",
                "::1",
            ):
                raise RuntimeError(
                    "SUWAPPU_MCP_URL must use HTTPS (HTTP is allowed only for localhost)"
                )
            headers["Authorization"] = f"Bearer {self.api_key}"

        if mode == "modern":
            headers["MCP-Protocol-Version"] = MCP_PROTOCOL_VERSION
            headers["Mcp-Method"] = method
            if method in {"tools/call", "prompts/get"} and isinstance(
                params.get("name"), str
            ):
                headers["Mcp-Name"] = encode_mcp_header_value(params["name"])
            elif method == "resources/read" and isinstance(params.get("uri"), str):
                headers["Mcp-Name"] = encode_mcp_header_value(params["uri"])
            return headers

        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.negotiated_protocol:
            headers["MCP-Protocol-Version"] = self.negotiated_protocol
        return headers

    def _post(
        self,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> requests.Response:
        response = requests.post(
            self.url,
            headers=headers,
            json=payload,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        return response

    def _next_id(self) -> int:
        self.request_id += 1
        return self.request_id

    def _send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        wire_mode = mode or ("modern" if self.era == "modern" else "legacy")
        clean_params = dict(params or {})
        wire_params = (
            modern_request_params(clean_params)
            if wire_mode == "modern"
            else clean_params
        )
        response = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_id(),
                "method": method,
                "params": wire_params,
            },
            self._headers(wire_mode, method, clean_params),
        )
        if wire_mode == "legacy":
            session_id = response.headers.get("Mcp-Session-Id")
            if session_id:
                self.session_id = session_id

        try:
            data = _decode_jsonrpc_response(response)
        except (RuntimeError, ValueError) as exc:
            if not response.ok:
                raise McpRequestError(
                    f"Suwappu MCP HTTP {response.status_code}",
                    response.status_code,
                ) from exc
            raise
        if "error" in data:
            error = data["error"]
            code = error.get("code") if isinstance(error, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            error_data = error.get("data") if isinstance(error, dict) else None
            raise McpRequestError(
                f"MCP error {code if code is not None else 'unknown'}: "
                f"{message or 'unknown error'}",
                response.status_code,
                code if isinstance(code, int) else None,
                error_data,
            )
        if not response.ok:
            raise McpRequestError(
                f"Suwappu MCP HTTP {response.status_code}",
                response.status_code,
            )
        result = data.get("result")
        if not isinstance(result, dict):
            raise RuntimeError(f"MCP method {method} returned no object result")
        if wire_mode == "modern":
            result_type = result.get("resultType")
            if result_type == "input_required":
                raise RuntimeError(
                    f"MCP method {method} requires another input round; this read-only "
                    "example does not auto-fulfil MRTR requests"
                )
            if result_type != "complete":
                raise RuntimeError(
                    f"MCP method {method} returned invalid 2026-07-28 "
                    f"resultType: {result_type!r}"
                )
        return result

    def _notify(
        self,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        response = self._post(
            {
                "jsonrpc": "2.0",
                "method": method,
                "params": params or {},
            },
            self._headers("legacy", method, params or {}),
        )
        response.raise_for_status()
        session_id = response.headers.get("Mcp-Session-Id")
        if session_id:
            self.session_id = session_id

    @staticmethod
    def _should_fall_back_to_legacy(exc: Exception) -> bool:
        if not isinstance(exc, McpRequestError):
            return False
        if exc.code in {-32020, -32022}:
            return False
        return exc.code == -32601 or 400 <= exc.status < 500

    def _connect_modern(self) -> dict[str, Any]:
        result = self._send("server/discover", mode="modern")
        versions = result.get("supportedVersions", [])
        if not isinstance(versions, list) or MCP_PROTOCOL_VERSION not in versions:
            offered = ", ".join(str(version) for version in versions) or "none"
            raise RuntimeError(
                f"MCP server discovery did not advertise {MCP_PROTOCOL_VERSION}; "
                f"offered: {offered}"
            )

        meta = result.get("_meta", {})
        server_info = meta.get(SERVER_INFO_META, {}) if isinstance(meta, dict) else {}
        if not isinstance(server_info, dict):
            server_info = {}
        self.era = "modern"
        self.negotiated_protocol = MCP_PROTOCOL_VERSION
        self.session_id = None
        return {
            "era": "modern",
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": result.get("capabilities", {}),
            "serverInfo": {
                "name": str(server_info.get("name", "unknown")),
                "version": str(server_info.get("version", "unknown")),
            },
        }

    def _connect_legacy(self) -> dict[str, Any]:
        result = self._send(
            "initialize",
            {
                "protocolVersion": LEGACY_MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
            mode="legacy",
        )
        self.era = "legacy"
        self.negotiated_protocol = str(
            result.get("protocolVersion", LEGACY_MCP_PROTOCOL_VERSION)
        )
        self._notify("notifications/initialized")
        return {
            "era": "legacy",
            "protocolVersion": self.negotiated_protocol,
            "capabilities": result.get("capabilities", {}),
            "serverInfo": result.get("serverInfo", {}),
        }

    def connect(self) -> dict[str, Any]:
        try:
            return self._connect_modern()
        except Exception as exc:
            if not self._should_fall_back_to_legacy(exc):
                raise
            return self._connect_legacy()

    def initialize(self) -> dict[str, Any]:
        """Backward-compatible alias for connect()."""
        return self.connect()

    def list_tools(self) -> list[dict[str, Any]]:
        result = self._send("tools/list")
        tools = result.get("tools", [])
        return tools if isinstance(tools, list) else []

    def list_resources(self) -> list[dict[str, Any]]:
        result = self._send("resources/list")
        resources = result.get("resources", [])
        return resources if isinstance(resources, list) else []

    def list_prompts(self) -> list[dict[str, Any]]:
        result = self._send("prompts/list")
        prompts = result.get("prompts", [])
        return prompts if isinstance(prompts, list) else []

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        result = self._send(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )
        content = result.get("content", [])
        text = next(
            (
                part.get("text")
                for part in content
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ),
            None,
        )

        if result.get("isError"):
            raise RuntimeError(text or "Suwappu MCP tool returned an error")

        if "structuredContent" in result:
            return result["structuredContent"]

        if text is not None:
            try:
                return printable(json.loads(text))
            except json.JSONDecodeError:
                return text

        return content


def assert_advisor_tool_allowed(name: str) -> None:
    if name not in ADVISOR_TOOL_ALLOWLIST:
        raise RuntimeError(
            f'Tool "{name}" is outside the advisor local allowlist. '
            "This example never calls transaction-preparation or execution tools."
        )


def call_advisor_tool(
    client: McpClient,
    name: str,
    arguments: dict[str, Any] | None = None,
) -> Any:
    assert_advisor_tool_allowed(name)
    return client.call_tool(name, arguments)


def parse_portfolio(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeError("Malformed get_portfolio result from MCP")

    raw_balances = value.get("balances", [])
    if not isinstance(raw_balances, list):
        raw_balances = []

    balances: list[dict[str, Any]] = []
    for raw in raw_balances:
        if not isinstance(raw, dict):
            continue
        usd_value = float(raw.get("usd_value", raw.get("usdValue", 0)))
        if usd_value < 0:
            raise RuntimeError("Portfolio contains an invalid usd_value")
        balances.append(
            {
                "symbol": str(raw.get("symbol", raw.get("token", ""))),
                "chain": str(raw.get("chain", "")),
                "balance": str(raw.get("balance", "0")),
                "usd_value": usd_value,
            }
        )

    reported_total = value.get("total_usd", value.get("totalUsd"))
    try:
        total_usd = float(reported_total)
    except (TypeError, ValueError):
        total_usd = sum(balance["usd_value"] for balance in balances)

    return {"balances": balances, "total_usd": total_usd}


def parse_prices(value: Any) -> dict[str, dict[str, float | None]]:
    if not isinstance(value, dict):
        raise RuntimeError("Malformed get_prices result from MCP")
    source = value.get("prices", value)
    if not isinstance(source, dict):
        return {}

    prices: dict[str, dict[str, float | None]] = {}
    for symbol, raw in source.items():
        if not isinstance(raw, dict):
            continue
        usd_raw = raw.get("usd", raw.get("priceUsd", raw.get("price_usd")))
        try:
            usd = float(usd_raw)
        except (TypeError, ValueError):
            continue
        if usd <= 0:
            continue

        change_raw = raw.get("change_24h", raw.get("change24h"))
        try:
            change = None if change_raw is None else float(change_raw)
        except (TypeError, ValueError):
            change = None

        prices[str(symbol).upper()] = {"usd": usd, "change_24h": change}
    return prices


def _is_held(balance: dict[str, Any]) -> bool:
    try:
        return float(balance["balance"]) > 0
    except (TypeError, ValueError):
        return False


def has_token_balances(balances: list[dict[str, Any]]) -> bool:
    """Whether shares of the whole wallet can be judged.

    The hosted get_portfolio tool reports native coins only, so a wallet full of
    USDC looks like 100% ETH until the server returns token balances.
    """
    return any(
        str(balance["symbol"]).upper() not in NATIVE_SYMBOLS for balance in balances
    )


def quote_candidates(
    portfolio: dict[str, Any],
    flags: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """Holdings to price for --quotes: flagged ones, or the largest native coin."""
    largest_first = sorted(
        portfolio["balances"],
        key=lambda balance: balance["usd_value"],
        reverse=True,
    )
    if not has_token_balances(largest_first):
        return largest_first[:1]
    candidates = []
    for flag in flags:
        if flag["action"] != "reduce_concentration":
            continue
        holding = next(
            (item for item in largest_first if item["symbol"] == flag["token"]),
            None,
        )
        if holding:
            candidates.append(holding)
    return candidates


def rule_based_analysis(
    portfolio: dict[str, Any],
    prices: dict[str, dict[str, float | None]],
) -> tuple[str, list[dict[str, str]]]:
    balances = portfolio.get("balances", [])
    total_usd = float(portfolio.get("total_usd", 0) or 0)
    flags: list[dict[str, str]] = []

    if total_usd <= 0:
        return "Portfolio has no positive USD valuation to analyze.", flags

    full_coverage = has_token_balances(balances)
    lines = [
        "=" * 55,
        "  PORTFOLIO ADVISORY REPORT",
        "=" * 55,
    ]
    if not full_coverage:
        lines.append(f"\n  COVERAGE: {NATIVE_ONLY_NOTE}")
    lines.append(
        "\n  1. CONCENTRATION RISK"
        if full_coverage
        else "\n  1. CONCENTRATION RISK (not scored: token balances missing)"
    )
    for balance in balances:
        pct = (float(balance["usd_value"]) / total_usd) * 100
        if balance["usd_value"] == 0 and _is_held(balance):
            lines.append(
                f"     NO PRICE: {balance['symbol']} on {balance['chain']} "
                "is held but has no USD value here"
            )
        elif not full_coverage:
            lines.append(
                f"     {balance['symbol']} on {balance['chain']}: "
                f"{pct:.1f}% of the native coins reported"
            )
        elif pct > 50:
            lines.append(
                f"     WARNING: {balance['symbol']} is {pct:.1f}% of portfolio (>50%)"
            )
            flags.append(
                {
                    "action": "reduce_concentration",
                    "token": str(balance["symbol"]),
                    "reason": (
                        f"Held asset is {pct:.1f}% of observed portfolio value "
                        "(>50% example threshold)"
                    ),
                }
            )
        elif pct > 30:
            lines.append(
                f"     WATCH: {balance['symbol']} at {pct:.1f}% — review concentration"
            )
        else:
            lines.append(f"     OK: {balance['symbol']} at {pct:.1f}%")

    lines.append("\n  2. MOMENTUM SIGNALS (24h)")
    for symbol, data in prices.items():
        change = data.get("change_24h")
        if change is None:
            lines.append(f"     N/A: {symbol} 24h change unavailable")
        elif change > 5:
            lines.append(
                f"     UP: {symbol} +{change:.1f}% — review concentration/risk"
            )
        elif change < -5:
            lines.append(f"     DOWN: {symbol} {change:.1f}% — research before acting")
        else:
            lines.append(f"     FLAT: {symbol} {change:+.1f}%")

    chains = {str(balance["chain"]) for balance in balances if balance.get("chain")}
    if full_coverage:
        score = f"Heuristic score: {min(10, len(balances) * 2 + len(chains))}/10"
    else:
        score = "Not scored: token balances missing"
    lines.extend(
        [
            "\n  3. DIVERSIFICATION",
            f"     {'Tokens held' if full_coverage else 'Native balances seen'}: "
            f"{len(balances)}",
            f"     Chains used: {len(chains)} ({', '.join(sorted(chains))})",
            f"     {score}",
        ]
    )

    stable_usd = sum(
        float(balance["usd_value"])
        for balance in balances
        if str(balance["symbol"]).upper() in STABLE_SYMBOLS
    )
    stable_pct = (stable_usd / total_usd) * 100
    lines.extend(
        [
            "\n  4. STABLECOIN RATIO",
            f"     Stablecoins: ${stable_usd:,.2f} ({stable_pct:.1f}%)"
            if full_coverage
            else "     Not scored: stablecoins are tokens, so they are not in this data",
        ]
    )
    if full_coverage and stable_pct < 10:
        lines.append(
            "     FLAG: Stablecoin allocation is below this example's 10% heuristic."
        )
        flags.append(
            {
                "action": "review_liquidity",
                "token": "USDC",
                "reason": (
                    "Observed stablecoin allocation is below the example's 10% "
                    "liquidity-review threshold"
                ),
            }
        )
    elif stable_pct > 60:
        lines.append(
            "     FLAG: Stablecoin allocation is above this example's 60% heuristic."
        )

    lines.append("\n  5. RESEARCH FLAGS")
    if flags:
        for index, flag in enumerate(flags, 1):
            lines.append(
                f"     {index}. {flag['action'].upper()} "
                f"{flag['token']}: {flag['reason']}"
            )
    else:
        lines.append(
            "     No heuristic flags triggered."
            if full_coverage
            else "     No concentration or liquidity flags: "
            "check the wallet's token balances before acting."
        )

    return "\n".join(lines), flags


def analyze_with_ai(
    portfolio: dict[str, Any],
    prices: dict[str, Any],
    chains: Any,
) -> str | None:
    if has_token_balances(portfolio["balances"]):
        scope = (
            "Discuss concentration, 24h moves, diversification, and stablecoin "
            "exposure."
        )
    else:
        scope = (
            f"Data gap: {NATIVE_ONLY_NOTE} Say this first. Discuss 24h moves only. "
            "Do not draw conclusions about concentration, diversification, or "
            "stablecoin and liquidity levels, and do not suggest selling or "
            "rebalancing."
        )

    prompt = f"""Analyze this crypto portfolio as a research exercise. Do not imply
that any trade has been approved or executed.

Portfolio:
{json.dumps(portfolio, indent=2)}

Prices:
{json.dumps(prices, indent=2)}

Supported chains:
{json.dumps(chains, indent=2)}

{scope}
Clearly label assumptions and research flags."""

    openai_key = os.environ.get("OPENAI_API_KEY")
    openai_model = os.environ.get("OPENAI_MODEL")
    if openai_key and openai_model:
        response = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {openai_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": openai_model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.3,
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    anthropic_model = os.environ.get("ANTHROPIC_MODEL")
    if anthropic_key and anthropic_model:
        response = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": anthropic_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            json={
                "model": anthropic_model,
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()["content"][0]["text"]

    return None


def verify_required_tools(tools: list[dict[str, Any]]) -> None:
    discovered = {
        str(tool.get("name"))
        for tool in tools
        if isinstance(tool, dict) and tool.get("name")
    }
    missing = ADVISOR_TOOL_ALLOWLIST - discovered
    if missing:
        raise RuntimeError(
            "Hosted MCP server is missing expected tools: " + ", ".join(sorted(missing))
        )


def render_catalog(client: McpClient) -> None:
    connected = client.connect()
    tools = client.list_tools()
    resources = client.list_resources()
    prompts = client.list_prompts()
    server = connected.get("serverInfo", {})

    print(
        f"Connected to {server.get('name', 'unknown')} "
        f"v{server.get('version', 'unknown')} "
        f"(MCP {connected.get('protocolVersion', 'unknown')}, "
        f"{connected.get('era', 'unknown')})"
    )
    print(f"\nTools ({len(tools)}):")
    for tool in tools:
        annotations = tool.get("annotations", {}) if isinstance(tool, dict) else {}
        name = str(tool.get("name", "unknown"))
        if annotations.get("readOnlyHint") is True:
            hint = "read-only hint"
        elif name == "execute_swap":
            hint = "unsigned transaction preparation"
        else:
            hint = "inspect semantics"
        print(f"  - {name} [{hint}]")

    print(f"\nResources ({len(resources)}):")
    for resource in resources:
        print(f"  - {resource.get('uri', 'unknown')}")

    print(f"\nPrompts ({len(prompts)}):")
    for prompt in prompts:
        print(f"  - {prompt.get('name', 'unknown')}")

    print(
        "\nMCP annotations are descriptive hints, not authorization. "
        "Clients still need a local capability policy."
    )


def show_illustrative_quotes(
    client: McpClient,
    portfolio: dict[str, Any],
    flags: list[dict[str, str]],
) -> None:
    holdings = quote_candidates(portfolio, flags)
    if not holdings:
        return
    print(
        "\nIllustrative quotes (--quotes): get_quote is read-only; "
        "no transaction is prepared, signed, or broadcast."
    )
    print("Prices are information, not a suggestion to trade.")

    for holding in holdings:
        symbol = holding["symbol"]
        if not _is_held(holding) or not holding.get("chain"):
            print(f"  Skip {symbol}: no usable held balance/chain.")
            continue

        amount = min(float(holding["balance"]), 0.1)
        try:
            quote = call_advisor_tool(
                client,
                "get_quote",
                {
                    "from_token": symbol,
                    "to_token": "USDC",
                    "amount": str(amount),
                    "chain": holding["chain"],
                },
            )
            if isinstance(quote, dict):
                output = quote.get("to_amount", quote.get("amount_out", "?"))
            else:
                output = "?"
            print(f"  {amount} {symbol} → {output} USDC on {holding['chain']}")
        except Exception as exc:  # Example CLI: report quote failure and continue.
            print(f"  Quote unavailable for {symbol}: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read-only Suwappu hosted-MCP portfolio advisor example"
    )
    parser.add_argument(
        "--catalog",
        action="store_true",
        help="inspect the public MCP tool/resource/prompt catalog; no API key required",
    )
    parser.add_argument(
        "--quotes",
        action="store_true",
        help="also request illustrative read-only get_quote results",
    )
    args = parser.parse_args()

    api_key = os.environ.get("SUWAPPU_API_KEY", "")
    client = McpClient(api_key)

    if args.catalog:
        render_catalog(client)
        return

    if not api_key:
        raise RuntimeError("SUWAPPU_API_KEY is required for portfolio analysis")

    wallet_address = os.environ.get("WALLET_ADDRESS", "")
    if not re.fullmatch(r"0x[a-fA-F0-9]{40}", wallet_address):
        raise RuntimeError(
            "WALLET_ADDRESS must be the authenticated agent's "
            "0x-prefixed managed EVM wallet"
        )

    connected = client.connect()
    tools = client.list_tools()
    verify_required_tools(tools)
    server = connected.get("serverInfo", {})
    print(
        f"Connected to {server.get('name', 'unknown')} "
        f"v{server.get('version', 'unknown')} via MCP "
        f"{connected.get('protocolVersion', 'unknown')} "
        f"({connected.get('era', 'unknown')}); discovered {len(tools)} tools."
    )
    print(
        "Advisor-local capability set: "
        + ", ".join(sorted(ADVISOR_TOOL_ALLOWLIST))
    )

    portfolio = parse_portfolio(
        call_advisor_tool(
            client,
            "get_portfolio",
            {"wallet_address": wallet_address},
        )
    )
    if not portfolio["balances"] or portfolio["total_usd"] <= 0:
        print(
            "get_portfolio returned no native coin with a USD value, so there is "
            "nothing to analyze. It does not report tokens such as USDC, so this "
            "does not mean that the wallet is empty."
        )
        return

    label = (
        "Portfolio value"
        if has_token_balances(portfolio["balances"])
        else "Native coins only, tokens not included"
    )
    print(f"\n{label}: ${portfolio['total_usd']:,.2f}")
    for balance in portfolio["balances"]:
        pct = (balance["usd_value"] / portfolio["total_usd"]) * 100
        print(
            f"  {balance['symbol']:>6} | {balance['balance']:>12} | "
            f"${balance['usd_value']:>10,.2f} | {pct:>5.1f}%"
        )

    symbols = sorted({balance["symbol"] for balance in portfolio["balances"]})
    prices = parse_prices(
        call_advisor_tool(
            client,
            "get_prices",
            {"symbols": ",".join(symbols)},
        )
    )
    chains = call_advisor_tool(client, "list_chains")

    report, flags = rule_based_analysis(portfolio, prices)
    ai_result = None
    try:
        ai_result = analyze_with_ai(portfolio, prices, chains)
    except requests.HTTPError as exc:
        print(f"AI notes unavailable: HTTP {exc.response.status_code}", file=sys.stderr)
    except (requests.RequestException, LookupError, TypeError, ValueError) as exc:
        print(f"AI notes unavailable: {type(exc).__name__}", file=sys.stderr)
    if ai_result:
        print("\nAI research notes:\n")
        print(printable(ai_result))
        print("\nHeuristic cross-check:\n")
    else:
        print(
            "\n(No AI notes — using the deterministic heuristic.)\n"
        )
    print(report)

    if args.quotes:
        show_illustrative_quotes(client, portfolio, flags)

    print(
        "\nDone. This example never calls execute_swap "
        "and never submits managed execution."
    )


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, requests.RequestException, ValueError) as exc:
        raise SystemExit(f"Error: {exc}") from exc
