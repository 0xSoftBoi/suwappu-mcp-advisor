export interface Balance {
  symbol: string;
  chain: string;
  balance: string;
  usd_value: number;
}

export interface PriceData {
  usd: number;
  change_24h: number | null;
}

export interface ResearchFlag {
  action: "reduce_concentration" | "review_liquidity";
  token: string;
  reason: string;
}

export interface Portfolio {
  balances: Balance[];
  total_usd: number;
}

const STABLE_SYMBOLS = new Set(["USDC", "USDT", "DAI"]);
const NATIVE_SYMBOLS = new Set(["ETH", "MATIC", "POL", "BNB", "SOL"]);

export const NATIVE_ONLY_NOTE =
  "get_portfolio returned native coins only. Token balances such as USDC are not included, and a chain whose balance could not be read is left out.";

/**
 * The hosted get_portfolio tool reports native coins only, so a wallet full of
 * USDC looks like 100% ETH. Shares of the whole wallet can only be judged once
 * the server returns at least one token balance.
 */
export function hasTokenBalances(balances: Balance[]): boolean {
  return balances.some(
    (balance) => !NATIVE_SYMBOLS.has(balance.symbol.toUpperCase()),
  );
}

/** Holdings to price for --quotes: flagged ones, or the largest native coin. */
export function quoteCandidates(
  portfolio: Portfolio,
  flags: ResearchFlag[],
): Balance[] {
  const largestFirst = [...portfolio.balances].sort(
    (a, b) => b.usd_value - a.usd_value,
  );
  if (!hasTokenBalances(portfolio.balances)) return largestFirst.slice(0, 1);
  return flags
    .filter((flag) => flag.action === "reduce_concentration")
    .flatMap(
      (flag) =>
        largestFirst.find((balance) => balance.symbol === flag.token) ?? [],
    );
}

export function ruleBasedAnalysis(
  portfolio: Portfolio,
  prices: Record<string, PriceData>,
): { report: string; flags: ResearchFlag[] } {
  const { balances, total_usd: totalUsd } = portfolio;
  const flags: ResearchFlag[] = [];

  if (!Number.isFinite(totalUsd) || totalUsd <= 0) {
    return {
      report: "Portfolio has no positive USD valuation to analyze.",
      flags,
    };
  }

  const fullCoverage = hasTokenBalances(balances);
  const lines: string[] = [
    "=".repeat(55),
    "  PORTFOLIO ADVISORY REPORT",
    "=".repeat(55),
  ];
  if (!fullCoverage) lines.push(`\n  COVERAGE: ${NATIVE_ONLY_NOTE}`);
  lines.push(
    fullCoverage
      ? "\n  1. CONCENTRATION RISK"
      : "\n  1. CONCENTRATION RISK (not scored: token balances missing)",
  );

  for (const balance of balances) {
    const pct = (balance.usd_value / totalUsd) * 100;
    if (balance.usd_value === 0 && Number(balance.balance) > 0) {
      lines.push(
        `     NO PRICE: ${balance.symbol} on ${balance.chain} is held but has no USD value here`,
      );
    } else if (!fullCoverage) {
      lines.push(
        `     ${balance.symbol} on ${balance.chain}: ${pct.toFixed(1)}% of the native coins reported`,
      );
    } else if (pct > 50) {
      lines.push(
        `     WARNING: ${balance.symbol} is ${pct.toFixed(1)}% of portfolio (>50%)`,
      );
      flags.push({
        action: "reduce_concentration",
        token: balance.symbol,
        reason: `Held asset is ${pct.toFixed(1)}% of observed portfolio value (>50% example threshold)`,
      });
    } else if (pct > 30) {
      lines.push(
        `     WATCH: ${balance.symbol} at ${pct.toFixed(1)}% — approaching concentration threshold`,
      );
    } else {
      lines.push(`     OK: ${balance.symbol} at ${pct.toFixed(1)}%`);
    }
  }

  lines.push("\n  2. MOMENTUM SIGNALS (24h)");
  for (const [symbol, data] of Object.entries(prices)) {
    const change = data.change_24h;
    if (change === null) {
      lines.push(`     N/A: ${symbol} 24h change unavailable`);
    } else if (change > 5) {
      lines.push(`     UP: ${symbol} +${change.toFixed(1)}% — review concentration/risk`);
    } else if (change < -5) {
      lines.push(`     DOWN: ${symbol} ${change.toFixed(1)}% — research before acting`);
    } else {
      lines.push(
        `     FLAT: ${symbol} ${change >= 0 ? "+" : ""}${change.toFixed(1)}%`,
      );
    }
  }

  lines.push("\n  3. DIVERSIFICATION");
  const chains = new Set(balances.map((balance) => balance.chain));
  lines.push(
    `     ${fullCoverage ? "Tokens held" : "Native balances seen"}: ${balances.length}`,
  );
  lines.push(`     Chains used: ${chains.size} (${[...chains].join(", ")})`);
  lines.push(
    fullCoverage
      ? `     Heuristic score: ${Math.min(10, balances.length * 2 + chains.size)}/10`
      : "     Not scored: token balances missing",
  );

  lines.push("\n  4. STABLECOIN RATIO");
  const stableUsd = balances
    .filter((balance) => STABLE_SYMBOLS.has(balance.symbol.toUpperCase()))
    .reduce((sum, balance) => sum + balance.usd_value, 0);
  const stablePct = (stableUsd / totalUsd) * 100;
  lines.push(
    fullCoverage
      ? `     Stablecoins: $${stableUsd.toLocaleString("en-US", {
          minimumFractionDigits: 2,
        })} (${stablePct.toFixed(1)}%)`
      : "     Not scored: stablecoins are tokens, so they are not in this data",
  );
  if (fullCoverage && stablePct < 10) {
    lines.push("     FLAG: Stablecoin allocation is below this example's 10% heuristic.");
    flags.push({
      action: "review_liquidity",
      token: "USDC",
      reason: "Observed stablecoin allocation is below the example's 10% liquidity-review threshold",
    });
  } else if (stablePct > 60) {
    lines.push("     FLAG: Stablecoin allocation is above this example's 60% heuristic.");
  }

  lines.push("\n  5. RESEARCH FLAGS");
  if (flags.length) {
    flags.forEach((flag, index) => {
      lines.push(
        `     ${index + 1}. ${flag.action.toUpperCase()} ${flag.token}: ${flag.reason}`,
      );
    });
  } else {
    lines.push(
      fullCoverage
        ? "     No heuristic flags triggered."
        : "     No concentration or liquidity flags: check the wallet's token balances before acting.",
    );
  }

  lines.push("");
  return { report: lines.join("\n"), flags };
}
