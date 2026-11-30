"""Quantitative valuation, WACC, two-way FCFF, DuPont, and Reverse-DCF engine.

Shared between automated verification tests and the interactive research workbench;
formulas mirror Layer 2 SQL views in sql/marts/ verbatim.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.optimize import brentq

DEFAULT_COUNTRY_ERP = {"US": 0.045, "IN": 0.0625}
DEFAULT_TERMINAL_G = {"US": 0.025, "IN": 0.045}
DEFAULT_STATUTORY_TAX = {"US": 0.21, "IN": 0.2517}


@dataclass(frozen=True)
class BetaResult:
    beta_raw: float
    beta_blume: float
    obs_weeks: int
    r_squared: float


def compute_blume_beta(
    stock_returns: pd.Series | np.ndarray,
    market_returns: pd.Series | np.ndarray,
    min_obs: int = 52,
) -> BetaResult | None:
    """Compute OLS Beta with Blume shrinkage: beta_adj = (2/3)*beta_raw + (1/3)."""
    s = np.asarray(stock_returns, dtype=float)
    m = np.asarray(market_returns, dtype=float)
    mask = np.isfinite(s) & np.isfinite(m)
    s, m = s[mask], m[mask]

    if len(s) < min_obs:
        return None

    var_m = float(np.var(m, ddof=1))
    if var_m <= 1e-12:
        return None

    cov_sm = float(np.cov(s, m, ddof=1)[0, 1])
    beta_raw = cov_sm / var_m
    beta_blume = (2.0 / 3.0) * beta_raw + (1.0 / 3.0)

    corr = np.corrcoef(s, m)[0, 1]
    r_sq = float(corr**2) if np.isfinite(corr) else 0.0
    return BetaResult(
        beta_raw=float(beta_raw),
        beta_blume=float(beta_blume),
        obs_weeks=int(len(s)),
        r_squared=r_sq,
    )


def compute_effective_tax_rate(
    tax_expense: float | None,
    pretax_income: float | None,
    market: str = "US",
) -> float:
    """Clamp effective tax rate to [0%, 45%], falling back to statutory rate."""
    if pretax_income is not None and pretax_income > 0 and tax_expense is not None:
        raw = tax_expense / pretax_income
        return float(min(max(raw, 0.0), 0.45))
    return DEFAULT_STATUTORY_TAX.get(market, 0.21)


def compute_wacc(
    risk_free_rate: float,
    beta_blume: float,
    market_cap: float,
    total_debt: float,
    gross_interest_expense: float | None,
    effective_tax_rate: float,
    market: str = "US",
    country_erp: float | None = None,
) -> dict[str, float]:
    """Compute country-adjusted CAPM Ke, clamped gross-interest Kd, and WACC.

    Uses strictly gross interest expense so net-cash firms never invert Kd.
    """
    erp = country_erp if country_erp is not None else DEFAULT_COUNTRY_ERP.get(market, 0.045)
    ke = risk_free_rate + beta_blume * erp

    if gross_interest_expense is not None and gross_interest_expense > 0 and total_debt > 0:
        raw_kd = gross_interest_expense / total_debt
        kd_pretax = float(min(max(raw_kd, risk_free_rate + 0.005), risk_free_rate + 0.080))
    else:
        kd_pretax = risk_free_rate + 0.015

    total_cap = max(market_cap, 0.0) + max(total_debt, 0.0)
    if total_cap <= 0:
        w_e, w_d = 1.0, 0.0
    else:
        w_e = max(market_cap, 0.0) / total_cap
        w_d = max(total_debt, 0.0) / total_cap

    wacc = w_e * ke + w_d * kd_pretax * (1.0 - effective_tax_rate)
    return {
        "risk_free_rate": float(risk_free_rate),
        "country_erp": float(erp),
        "cost_of_equity": float(ke),
        "cost_of_debt_pretax": float(kd_pretax),
        "weight_equity": float(w_e),
        "weight_debt": float(w_d),
        "wacc": float(wacc),
    }


def compute_two_stage_dcf(
    base_fcff: float,
    growth_rate: float,
    wacc: float,
    terminal_growth: float,
    horizon: int = 5,
) -> float:
    """Two-stage Enterprise Value DCF with explicit horizon and Gordon terminal value."""
    if wacc <= terminal_growth + 1e-6:
        raise ValueError("WACC must strictly exceed terminal_growth.")
    pv = 0.0
    cf = float(base_fcff)
    for t in range(1, horizon + 1):
        cf *= 1.0 + growth_rate
        pv += cf / ((1.0 + wacc) ** t)
    terminal_val = (cf * (1.0 + terminal_growth)) / (wacc - terminal_growth)
    pv += terminal_val / ((1.0 + wacc) ** horizon)
    return float(pv)


def solve_reverse_dcf_cagr(
    enterprise_value: float,
    base_fcff: float,
    wacc: float,
    terminal_growth: float,
    horizon: int = 5,
    lower_bound: float = -0.40,
    upper_bound: float = 1.50,
) -> float | None:
    """Solve for the implied horizon-year FCF CAGR equating DCF(g) == Enterprise Value."""
    if enterprise_value <= 0 or base_fcff <= 0 or wacc <= terminal_growth + 0.005:
        return None

    def objective(g: float) -> float:
        return compute_two_stage_dcf(base_fcff, g, wacc, terminal_growth, horizon) - enterprise_value

    f_lo = objective(lower_bound)
    f_hi = objective(upper_bound)
    if f_lo > 0 or f_hi < 0:
        return None
    return float(brentq(objective, lower_bound, upper_bound, xtol=1e-10))


def compute_two_way_fcff(
    ebit: float,
    da: float,
    capex: float,
    cfo: float,
    gross_interest_expense: float,
    effective_tax_rate: float,
    receivables_cur: float,
    receivables_prev: float,
    inventory_cur: float,
    inventory_prev: float,
    payables_cur: float,
    payables_prev: float,
    revenue: float,
    analysis_template: str = "CORPORATE_NON_FIN",
) -> dict[str, float | None]:
    """Compute non-cash ΔNWC and two-way FCFF reconciliation (gated by analysis_template)."""
    if analysis_template != "CORPORATE_NON_FIN":
        return {
            "nopat": None,
            "delta_nwc": None,
            "fcff_nopat": None,
            "fcff_cfo": None,
            "reconciliation_gap_pct": None,
        }

    capex_pos = abs(capex)
    nopat = ebit * (1.0 - effective_tax_rate)
    delta_rec = receivables_cur - receivables_prev
    delta_inv = inventory_cur - inventory_prev
    delta_pay = payables_cur - payables_prev
    delta_nwc = delta_rec + delta_inv - delta_pay

    fcff_nopat = nopat + da - capex_pos - delta_nwc
    after_tax_int = max(gross_interest_expense, 0.0) * (1.0 - effective_tax_rate)
    fcff_cfo = cfo + after_tax_int - capex_pos

    denom = max(abs(fcff_cfo), abs(revenue) * 0.01, 1e-9)
    gap_pct = abs(fcff_nopat - fcff_cfo) / denom
    return {
        "nopat": float(nopat),
        "delta_receivables": float(delta_rec),
        "delta_inventory": float(delta_inv),
        "delta_payables": float(delta_pay),
        "delta_nwc": float(delta_nwc),
        "fcff_nopat": float(fcff_nopat),
        "fcff_cfo": float(fcff_cfo),
        "reconciliation_gap_pct": float(gap_pct),
    }


def compute_five_factor_dupont(
    net_income: float,
    pretax_income: float,
    ebit: float,
    revenue: float,
    avg_assets: float,
    avg_equity_parent: float,
) -> dict[str, float]:
    """Compute exact 5-Factor DuPont decomposition whose product equals ROE."""
    tax_burden = net_income / pretax_income
    interest_burden = pretax_income / ebit
    ebit_margin = ebit / revenue
    asset_turnover = revenue / avg_assets
    financial_leverage = avg_assets / avg_equity_parent
    roe_direct = net_income / avg_equity_parent
    roe_product = (
        tax_burden * interest_burden * ebit_margin * asset_turnover * financial_leverage
    )
    return {
        "tax_burden": float(tax_burden),
        "interest_burden": float(interest_burden),
        "ebit_margin": float(ebit_margin),
        "asset_turnover": float(asset_turnover),
        "financial_leverage": float(financial_leverage),
        "roe_direct": float(roe_direct),
        "roe_product": float(roe_product),
    }
