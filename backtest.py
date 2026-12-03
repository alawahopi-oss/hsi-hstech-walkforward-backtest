#!/usr/bin/env python3
"""
恒生科技 / 恒生指数 次日预判 walk-forward 回测引擎 (v1)

目标:比较三组区间方法(中值与 P(涨) 三组共用,只比区间/校准):
  (A) 现有规则:宽度 = max(2.5pp, 1.5 x 过去5日平均绝对涨跌幅),中值居中;
      前两次打分连续偏离则下一次宽度 +0.5pp,命中后清零。
  (B) sigma 混合 80% 名义覆盖:半宽 = 1.28*sigma,sigma 为 GARCH(1,1)-t /
      EWMA(lam=0.94) / 已实现波动率(20日滚动标准差) / VHSI/sqrt(252) 的加权混合。
  (C) (B) + 波动率归一化保形预测 ACI:分数 s=|实际-中值|/sigma,滚动 90 天
      窗口取分位数定半宽,ACI 更新 gamma=0.02。

中值模型:主用中值 = 0%(零变化),三组共用,最透明。
P(涨)模型:walk-forward 逻辑回归,特征为前一日涨跌幅和 5 日涨跌幅,
expanding window,只用 t 日及以前数据拟合;三组共用。

设计要点(防泄露):
  * 120 个交易日热身期之后开始评估。
  * 每个交易日 t 预测下一个交易日 t+1 的收盘(周五->周一;只对交易日
    目标打分,与实盘"周末预判永不打分"一致——回测输入本身就是交易日
    序列,因此 t+1 恒为下一个交易日)。
  * 所有特征和波动率估计只能用 t 日及以前的数据。
  * GARCH 最多每 20 个交易日重拟合一次(节流,见 README)。

输入:
  data/hsi_hstech_daily.csv,列:date,hsi_close,hstech_close,
  hsi_ret_pct,hstech_ret_pct(涨跌幅列可选,缺失时由收盘价算出)。
  可选 data/features_daily.csv:date + vhsi 列(VHSI 指数水平,年化 %),
  用于 (B)/(C) 的 VHSI/sqrt(252) 分量;缺失则该分量去掉并重新归一化权重。

用法:
  python3 backtest.py                       # 用真实数据跑全量
  python3 backtest.py --synthetic 600       # 用合成数据跑(代码测试用)
  python3 backtest.py --synthetic 200 --outdir results_synth200
  python3 backtest.py --data data/other.csv --no-garch

输出:
  results/scores_by_method.csv   每组方法 x 每个指数的评分汇总
  results/per_prediction.csv     逐日逐方法的预测明细(可审计)
  results/RESULTS_SUMMARY.md     数字 + 所用约定 + 运行耗时

恒科断点说明:恒生科技指数 2026-12-07 由 30 只成分股扩到 50 只。
回测数据截至 2026-12-02,处于断点之前;结果不直接外推到扩容后的指数。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

BASE = Path(__file__).resolve().parent
DATA = BASE / "data" / "hsi_hstech_daily.csv"
FEATURES = BASE / "data" / "features_daily.csv"
DEFAULT_OUT = BASE / "results"

# ---------------------------------------------------------------- 参数
WARMUP = 120            # 热身期(交易日),之后开始评估
NOMINAL_COVERAGE = 0.80
Z80 = 1.2815515655446004  # Normal 80% 双侧区间半宽系数(即 90% 分位数)
ALPHA_TARGET = 0.20     # 目标 miscoverage = 1 - 0.80
ACI_GAMMA = 0.02
ACI_WINDOW = 90         # 保形分数滚动窗口(天)
ACI_MIN_HISTORY = 20    # 分数历史少于该数时用 1.28 代替分位数
ACI_ALPHA_MIN, ACI_ALPHA_MAX = 0.05, 0.50
EWMA_LAMBDA = 0.94
RV_WINDOW = 20
GARCH_REFIT_EVERY = 20  # GARCH 最多每 20 个交易日重拟合一次
GARCH_MAX_OBS = 1000    # GARCH 拟合最多用最近 1000 个观测(提速)
LOGIT_MIN_TRAIN = 30    # 逻辑回归最少训练样本

# sigma 混合基础权重(四分量齐全时);缺失分量去掉后按比例重新归一化。
BLEND_WEIGHTS = {"garch": 0.40, "ewma": 0.25, "rv": 0.20, "vhsi": 0.15}

INDEXES = [
    ("hsi", "hsi_close", "hsi_ret_pct", "恒生指数"),
    ("hstech", "hstech_close", "hstech_ret_pct", "恒生科技"),
]

warnings.filterwarnings("ignore")


# ---------------------------------------------------------------- 工具
def wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson 95% 置信区间(覆盖率用)。"""
    if n == 0:
        return float("nan"), float("nan")
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def winkler_score(y: float, lo: float, hi: float, alpha: float = 0.20) -> float:
    """Winkler 区间分数(alpha=0.2,对应 80% 区间);越小越好,单位:百分点。"""
    width = hi - lo
    if y < lo:
        return width + (2.0 / alpha) * (lo - y)
    if y > hi:
        return width + (2.0 / alpha) * (y - hi)
    return width


def crps_normal(y: float, mu: float, sigma: float) -> float:
    """Normal(mu, sigma) 的 CRPS;越小越好,单位:百分点。

    CRPS = sigma * [ z*(2*Phi(z)-1) + 2*phi(z) - 1/sqrt(pi) ], z=(y-mu)/sigma。
    """
    sigma = max(sigma, 1e-8)
    z = (y - mu) / sigma
    return sigma * (
        z * (2.0 * stats.norm.cdf(z) - 1.0)
        + 2.0 * stats.norm.pdf(z)
        - 1.0 / math.sqrt(math.pi)
    )


def safe_log_loss(p_up: float, y_up: int) -> float:
    p = min(max(p_up, 1e-6), 1 - 1e-6)
    return -(math.log(p) if y_up else math.log(1 - p))


# ---------------------------------------------------------------- 数据
def load_prices(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, parse_dates=["date"])
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    for _, close_col, ret_col, _ in INDEXES:
        if ret_col not in df.columns:
            df[ret_col] = 100.0 * df[close_col].pct_change()
        df[ret_col] = pd.to_numeric(df[ret_col], errors="coerce")
    # 首行涨跌幅无前一日对照为 NaN；NaN 会污染 cumprod（逻辑回归 5 日收益全为 NaN，
    # 拟合必失败）和 GARCH 拟合窗口（t<1000 时窗口含 NaN，拟合必失败），故去掉
    # 涨跌幅缺失的行（本数据仅首行 2021-12-01）。2026-12-02 修复：修复前全量
    # 结果因该缺陷作废（GARCH 失败 880 次、逻辑回归 1110 次全部退回 P=0.5）。
    df = df.dropna(subset=[ret_col for _, _, ret_col, _ in INDEXES]).reset_index(drop=True)
    return df


def load_features(path: Path) -> pd.DataFrame | None:
    """可选特征文件。识别 vhsi 列(大小写/别名宽容)。"""
    if not path.exists():
        return None
    f = pd.read_csv(path, parse_dates=["date"])
    f = f.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    vhsi_col = None
    for c in f.columns:
        if c.lower() in ("vhsi", "vhsi_close", "vhsi_index", "hsi_volatility_index"):
            vhsi_col = c
            break
    if vhsi_col is None:
        return None
    out = f[["date", vhsi_col]].rename(columns={vhsi_col: "vhsi"})
    out["vhsi"] = pd.to_numeric(out["vhsi"], errors="coerce")
    return out


def generate_synthetic(n_days: int = 600, seed: int = 42) -> pd.DataFrame:
    """合成数据(仅用于代码测试,已知波动率的假收益,明确标注)。

    两指数日收益:随机波动率 AR(1) + 正态新息,相关系数 0.88(与技能
    文件一致:两指数相关性 0.88,不是独立押注)。恒指日波动率基准 1.0%,
    恒科 1.5%。价格起点:恒指 22000,恒科 3500。
    """
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    # 随机波动率: log sigma AR(1), phi=0.9, 扰动 sd=0.30
    def stoch_vol(base: float, n: int) -> np.ndarray:
        log_s = np.full(n, math.log(base))
        eps = rng.normal(0, 0.30, size=n)
        for t in range(1, n):
            log_s[t] = math.log(base) + 0.9 * (log_s[t - 1] - math.log(base)) + eps[t]
        return np.exp(log_s)

    sig_hsi = stoch_vol(1.0, n_days)
    sig_hstech = stoch_vol(1.5, n_days)
    z1 = rng.normal(size=n_days)
    z2 = 0.88 * z1 + math.sqrt(1 - 0.88**2) * rng.normal(size=n_days)
    ret_hsi = sig_hsi * z1
    ret_hstech = sig_hstech * z2
    hsi_close = 22000.0 * np.cumprod(1 + ret_hsi / 100.0)
    hstech_close = 3500.0 * np.cumprod(1 + ret_hstech / 100.0)
    return pd.DataFrame(
        {
            "date": dates,
            "hsi_close": hsi_close,
            "hstech_close": hstech_close,
            "hsi_ret_pct": ret_hsi,
            "hstech_ret_pct": ret_hstech,
        }
    )


# ---------------------------------------------------------------- 波动率
def ewma_sigma(rets: np.ndarray, lam: float = EWMA_LAMBDA) -> np.ndarray:
    """EWMA 波动率序列:sigma[t] 由截至 t 的收益估计(供预测 t+1 用)。

    v[t] = lam*v[t-1] + (1-lam)*r[t]^2 的指数加权均方,开方即 sigma。
    用 pandas ewm 实现(等价,向量化)。
    """
    sq = pd.Series(rets**2)
    var = sq.ewm(alpha=1 - lam, adjust=False).mean().to_numpy()
    return np.sqrt(np.maximum(var, 1e-12))


def rv_sigma(rets: np.ndarray, window: int = RV_WINDOW) -> np.ndarray:
    """20 日滚动标准差(已实现波动率),sigma[t] 只用截至 t 的收益。"""
    s = pd.Series(rets)
    return s.rolling(window).std(ddof=1).to_numpy()


class GarchForecaster:
    """GARCH(1,1)-t 一步波动率预测,最多每 GARCH_REFIT_EVERY 个交易日重拟合。

    两次重拟合之间沿用上一次拟合的一步预测 sigma(节流的代价,见 README)。
    arch 包不可用或拟合失败时,该分量缺失,混合权重重新归一化。
    """

    def __init__(self, refit_every: int = GARCH_REFIT_EVERY, enabled: bool = True):
        self.refit_every = refit_every
        self.enabled = enabled
        self.available = False
        self._sigma = np.nan
        self._next_refit = -1
        self.refits = 0
        self.failures = 0
        if enabled:
            try:
                from arch import arch_model  # noqa: F401

                self.available = True
            except Exception:
                self.available = False

    def sigma_for(self, t: int, rets_up_to_t: np.ndarray) -> float:
        """返回预测 t+1 用的 sigma(单位:百分点)。"""
        if not self.available or len(rets_up_to_t) < 60:
            return float("nan")
        if t >= self._next_refit or not np.isfinite(self._sigma):
            try:
                from arch import arch_model

                data = rets_up_to_t[-GARCH_MAX_OBS:]
                model = arch_model(data, vol="Garch", p=1, q=1, dist="t", rescale=False)
                res = model.fit(disp="off", show_warning=False)
                var = float(res.forecast(horizon=1).variance.values[-1, 0])
                self._sigma = math.sqrt(max(var, 1e-12))
                self._next_refit = t + self.refit_every
                self.refits += 1
            except Exception:
                self.failures += 1
                if not np.isfinite(self._sigma):
                    return float("nan")
        return float(self._sigma)


def blend_sigma(components: dict[str, float]) -> tuple[float, dict[str, float]]:
    """sigma 加权混合。缺失分量去掉,剩余权重按比例重新归一化。

    返回 (混合 sigma, 实际使用的权重字典)。混合的是 sigma 本身(非方差),
    约定见 README。
    """
    avail = {k: v for k, v in components.items() if v is not None and np.isfinite(v)}
    if not avail:
        return float("nan"), {}
    w_sum = sum(BLEND_WEIGHTS[k] for k in avail)
    weights = {k: BLEND_WEIGHTS[k] / w_sum for k in avail}
    return float(sum(weights[k] * avail[k] for k in avail)), weights


# ---------------------------------------------------------------- P(涨)模型
class UpProbModel:
    """walk-forward 逻辑回归 P(涨):特征 [前一日涨跌幅, 5日涨跌幅]。

    训练样本为 (特征@ s 日, 目标 = 涨跌幅@ s+1 是否 >0),s 只取 <= t-1
    (目标 s+1 <= t,全部已知)。expanding window,每天重拟合(可节流)。
    拟合失败/样本不足/只有一类时退回 P=0.5 并计数。
    """

    def __init__(self, refit_every: int = 1):
        self.refit_every = refit_every
        self._p = 0.5
        self._next_refit = -1
        self.fallbacks = 0
        self.fits = 0

    def p_up_for(self, t: int, rets: np.ndarray) -> float:
        """预测 t+1 上涨的概率。rets 为截至 t 的日涨跌幅序列(%)。"""
        if t < self._next_refit:
            return self._p
        self._next_refit = t + self.refit_every
        try:
            from sklearn.linear_model import LogisticRegression

            # 训练对:特征用 s 日及以前,目标用 s+1 日; s+1 <= t
            # s 从 5 开始(需要 5 日涨跌幅),到 t-1 为止。
            idx = np.arange(5, t)  # s 值
            if len(idx) < LOGIT_MIN_TRAIN:
                raise ValueError("训练样本不足")
            r1 = rets[idx]  # 前一日涨跌幅 = s 日当日的
            r5 = 100.0 * (
                np.cumprod(1 + rets / 100.0)[idx]
                / np.cumprod(1 + rets / 100.0)[idx - 5]
                - 1.0
            )
            X = np.column_stack([r1, r5])
            y = (rets[idx + 1] > 0).astype(int)
            if y.min() == y.max():
                raise ValueError("目标只有一类")
            clf = LogisticRegression(C=1.0, solver="lbfgs", max_iter=1000)
            clf.fit(X, y)
            x_t = np.array(
                [[rets[t], 100.0 * (np.prod(1 + rets[t - 4 : t + 1] / 100.0) - 1.0)]]
            )
            self._p = float(clf.predict_proba(x_t)[0, 1])
            self.fits += 1
        except Exception:
            self._p = 0.5
            self.fallbacks += 1
        return self._p


# ---------------------------------------------------------------- 回测主循环
def run_backtest(
    df: pd.DataFrame,
    features: pd.DataFrame | None,
    warmup: int = WARMUP,
    use_garch: bool = True,
    logit_refit_every: int = 1,
    garch_refit_every: int = GARCH_REFIT_EVERY,
    lag_features: int = 0,
) -> tuple[pd.DataFrame, dict]:
    """返回 (逐日明细 DataFrame, 运行诊断 dict)。

    明细每行 = 一个预测日 t x 一个指数 x 三种方法。实际值 = t+1 日涨跌幅。
    lag_features=1 时所有特征/波动率只用至 t-1 日的数据(严格 15:45 敏感性:
    日收盘数据无法区分 15:45 与 16:00,滞后一期是最保守的近似),目标仍为 t+1 日。
    """
    n = len(df)
    dates = df["date"]
    vhsi = None
    if features is not None:
        merged = df[["date"]].merge(features, on="date", how="left")
        vhsi = merged["vhsi"].to_numpy(dtype=float)  # 年化 %,缺失为 NaN

    # 预计算向量化波动率分量(全部只用截至当日的数据,无泄露:
    # EWMA/RV 的滚动窗口在 t 日只含 <=t 的收益)。
    ewma: dict[str, np.ndarray] = {}
    rv: dict[str, np.ndarray] = {}
    rets: dict[str, np.ndarray] = {}
    for key, _, ret_col, _ in INDEXES:
        r = df[ret_col].to_numpy(dtype=float)
        rets[key] = r
        ewma[key] = ewma_sigma(r)
        rv[key] = rv_sigma(r)

    garch = {key: GarchForecaster(refit_every=garch_refit_every, enabled=use_garch) for key, *_ in INDEXES}
    logit = {key: UpProbModel(refit_every=logit_refit_every) for key, *_ in INDEXES}

    # 方法 A 的连续偏离计数(按指数 x 方法 A 自身历史);命中后清零。
    miss_streak_a: dict[str, int] = {key: 0 for key, *_ in INDEXES}
    # 方法 C 的 ACI 状态(按指数):alpha_t 与保形分数历史。
    aci_alpha: dict[str, float] = {key: ALPHA_TARGET for key, *_ in INDEXES}
    aci_scores: dict[str, list[float]] = {key: [] for key, *_ in INDEXES}

    rows: list[dict] = []
    for t in range(warmup, n - 1):
        for key, _, ret_col, _ in INDEXES:
            r = rets[key]
            actual = float(r[t + 1])  # 目标: t+1 日实际涨跌幅(%)
            # tt 为特征/波动率的截止日:lag_features=0 时用 t 日收盘(主运行);
            # lag_features=1 时只用至 t-1 日收盘(严格 15:45 敏感性)。
            tt = t - lag_features
            p_up = logit[key].p_up_for(tt, r[: tt + 1])

            # ---- sigma 各分量(只用 <=tt 的数据)
            g = garch[key].sigma_for(tt, r[: tt + 1])
            e = float(ewma[key][tt]) if np.isfinite(ewma[key][tt]) else float("nan")
            v = float(rv[key][tt]) if np.isfinite(rv[key][tt]) else float("nan")
            vh = float("nan")
            if vhsi is not None and np.isfinite(vhsi[tt]):
                vh = float(vhsi[tt]) / math.sqrt(252.0)  # 年化 % -> 日 %
            sigma_b, w_used = blend_sigma(
                {"garch": g, "ewma": e, "rv": v, "vhsi": vh}
            )
            if not np.isfinite(sigma_b):
                # 极端兜底:20 日滚动标准差;再无则用全样本至今的标准差。
                sigma_b = float(np.nanstd(r[max(0, tt - 19) : tt + 1]))

            # ---- (A) 现有规则
            mean_abs5 = float(np.mean(np.abs(r[tt - 4 : tt + 1])))
            width_a = max(2.5, 1.5 * mean_abs5)
            if miss_streak_a[key] >= 2:
                width_a += 0.5
            half_a = width_a / 2.0

            # ---- (B) sigma 混合 80%
            half_b = Z80 * sigma_b

            # ---- (C) (B) + ACI
            hist = aci_scores[key][-ACI_WINDOW:]
            if len(hist) >= ACI_MIN_HISTORY:
                q_level = 1.0 - aci_alpha[key]
                q = float(np.quantile(hist, q_level, method="linear"))
            else:
                q = Z80
            half_c = q * sigma_b

            for method, half in (("A", half_a), ("B", half_b), ("C", half_c)):
                lo, hi = -half, half  # 中值 = 0%
                hit = bool(lo <= actual <= hi)
                rows.append(
                    {
                        "pred_date": dates.iloc[t],
                        "target_date": dates.iloc[t + 1],
                        "index": key,
                        "method": method,
                        "actual_ret_pct": actual,
                        "median_pct": 0.0,
                        "lo_pct": lo,
                        "hi_pct": hi,
                        "half_width_pp": half,
                        "width_pp": 2 * half,
                        "hit": hit,
                        "p_up": p_up,
                        "sigma_blend_pct": sigma_b,
                        "sigma_implied_pct": half / Z80,
                        "winkler_pp": winkler_score(actual, lo, hi),
                        "crps_pp": crps_normal(actual, 0.0, half / Z80),
                        "brier": (p_up - (1 if actual > 0 else 0)) ** 2,
                        "log_loss": safe_log_loss(p_up, 1 if actual > 0 else 0),
                        "garch_sigma_pct": g,
                        "ewma_sigma_pct": e,
                        "rv_sigma_pct": v,
                        "vhsi_sigma_pct": vh,
                    }
                )

            # ---- 用实际结果更新状态(只影响 t+1 及以后的预测,无泄露)
            s_b = abs(actual - 0.0) / sigma_b if sigma_b > 0 else float("nan")
            if np.isfinite(s_b):
                aci_scores[key].append(float(s_b))
            # ACI 更新:alpha_{t+1} = alpha_t + gamma*(0.20 - err),err=1 偏离/0 命中
            err_c = 0 if (-half_c <= actual <= half_c) else 1
            aci_alpha[key] = float(
                np.clip(
                    aci_alpha[key] + ACI_GAMMA * (ALPHA_TARGET - err_c),
                    ACI_ALPHA_MIN,
                    ACI_ALPHA_MAX,
                )
            )
            # A 的连续偏离计数
            if -half_a <= actual <= half_a:
                miss_streak_a[key] = 0
            else:
                miss_streak_a[key] += 1

    detail = pd.DataFrame(rows)
    diag = {
        "n_days": n,
        "n_eval_days": max(0, n - 1 - warmup),
        "warmup": warmup,
        "vhsi_available": features is not None,
        "garch_available": {k: garch[k].available for k, *_ in INDEXES},
        "garch_refits": {k: garch[k].refits for k, *_ in INDEXES},
        "garch_failures": {k: garch[k].failures for k, *_ in INDEXES},
        "logit_fits": {k: logit[k].fits for k, *_ in INDEXES},
        "logit_fallbacks": {k: logit[k].fallbacks for k, *_ in INDEXES},
        "final_aci_alpha": dict(aci_alpha),
        "date_range": (
            (str(dates.iloc[0].date()), str(dates.iloc[-1].date())) if n else None
        ),
    }
    return detail, diag


# ---------------------------------------------------------------- 评分汇总
def summarize(detail: pd.DataFrame) -> pd.DataFrame:
    """每组方法 x 每个指数的评分汇总。"""
    out: list[dict] = []
    for (method, key), g in detail.groupby(["method", "index"]):
        n = len(g)
        hits = int(g["hit"].sum())
        cov = hits / n if n else float("nan")
        lo_ci, hi_ci = wilson_ci(hits, n)
        # 波动率三分位覆盖率:按 sigma_blend 在该指数评估样本内的三分位分
        terc = {}
        try:
            qs = g["sigma_blend_pct"].quantile([1 / 3, 2 / 3]).to_numpy()
            bins = pd.cut(
                g["sigma_blend_pct"],
                bins=[-np.inf, qs[0], qs[1], np.inf],
                labels=["low", "mid", "high"],
            )
            for lab in ("low", "mid", "high"):
                sub = g[bins == lab]
                terc[f"cov_{lab}_vol"] = (
                    float(sub["hit"].mean()) if len(sub) else float("nan")
                )
                terc[f"n_{lab}_vol"] = int(len(sub))
        except Exception:
            terc = {f"cov_{lab}_vol": float("nan") for lab in ("low", "mid", "high")}
            terc.update({f"n_{lab}_vol": 0 for lab in ("low", "mid", "high")})
        out.append(
            {
                "method": method,
                "index": key,
                "n": n,
                "hits": hits,
                "coverage": cov,
                "wilson_lo": lo_ci,
                "wilson_hi": hi_ci,
                "mean_width_pp": float(g["width_pp"].mean()),
                "median_width_pp": float(g["width_pp"].median()),
                "mean_winkler_pp": float(g["winkler_pp"].mean()),
                "mean_crps_pp": float(g["crps_pp"].mean()),
                "mean_brier": float(g["brier"].mean()),
                "mean_log_loss": float(g["log_loss"].mean()),
                **terc,
            }
        )
    cols = [
        "method", "index", "n", "hits", "coverage", "wilson_lo", "wilson_hi",
        "mean_width_pp", "median_width_pp", "mean_winkler_pp", "mean_crps_pp",
        "mean_brier", "mean_log_loss",
        "cov_low_vol", "n_low_vol", "cov_mid_vol", "n_mid_vol",
        "cov_high_vol", "n_high_vol",
    ]
    return pd.DataFrame(out, columns=cols).sort_values(["index", "method"]).reset_index(drop=True)


def write_summary(
    scores: pd.DataFrame,
    diag: dict,
    elapsed_s: float,
    outdir: Path,
    source_desc: str,
    synthetic: bool,
) -> Path:
    name_map = {"hsi": "恒生指数", "hstech": "恒生科技"}
    lines = []
    lines.append("# Walk-forward 回测结果汇总")
    lines.append("")
    lines.append(f"- 数据来源:{source_desc}")
    if synthetic:
        lines.append("- **注意:本次运行使用合成数据(已知波动率的假收益),仅用于验证代码能跑通,数字不代表真实市场。**")
    lines.append(f"- 数据区间:{diag['date_range'][0]} 至 {diag['date_range'][1]},共 {diag['n_days']} 个交易日;热身期 {diag['warmup']} 天;评估日 {diag['n_eval_days']} 天")
    lines.append("- 恒科断点:恒生科技 2026-12-07 由 30 只扩到 50 只;回测数据截至 2026-12-02,处于断点之前,结果不直接外推到扩容后。")
    lines.append(f"- VHSI 数据:{'有' if diag['vhsi_available'] else '无(该分量已去掉,权重重新归一化)'}")
    lines.append(f"- GARCH 可用:{diag['garch_available']},重拟合次数:{diag['garch_refits']},失败次数:{diag['garch_failures']} (最多每 20 个交易日重拟合一次)")
    lines.append(f"- 逻辑回归拟合次数:{diag['logit_fits']},退回 P=0.5 次数:{diag['logit_fallbacks']}")
    lines.append(f"- ACI 最终 alpha(目标 miscoverage 0.20):{diag['final_aci_alpha']}")
    lines.append(f"- 运行耗时:{elapsed_s:.1f} 秒")
    lines.append("")
    lines.append("## 约定")
    lines.append("- 中值 = 0%(零变化),三组方法共用;P(涨)为 walk-forward 逻辑回归(特征:前一日涨跌幅、5 日涨跌幅,expanding window),三组共用。")
    lines.append("- 命中 = 实际收盘涨跌幅落在预测区间内;预测日 t 预测下一个交易日 t+1(周五->周一),只对交易日目标打分。")
    lines.append("- (A) 宽度 = max(2.5pp, 1.5×过去 5 日平均绝对涨跌幅),连续两次偏离则下一次 +0.5pp,命中后清零。")
    lines.append("- (B) 半宽 = 1.28×σ,σ 为 GARCH(0.40)/EWMA λ=0.94(0.25)/已实现波动率 20 日(0.20)/VHSI/√252(0.15)的加权混合(混合的是 σ 本身;缺失分量去掉后权重按比例重新归一化)。")
    lines.append("- (C) 半宽 = q×σ,q 为过去 90 天保形分数 s=|实际-中值|/σ 在 1-α_t 水平的分位数;α 初值 0.20,每步 α_{t+1}=clip(α_t+0.02×(0.20-err_t),0.05,0.50),err=1 偏离/0 命中;分数历史 <20 天时 q=1.28。")
    lines.append("- Winkler α=0.2;CRPS 用 Normal(中值,σ_implied),其中 σ_implied=半宽/1.28;Brier 与对数分数用共用的 P(涨)模型;永远猜 50/50 的基准:Brier 0.25,对数分数 0.693。")
    lines.append("- 覆盖率附 Wilson 95% 置信区间;另报按 σ 三分位分的覆盖率。")
    lines.append("")
    lines.append("## 每组方法 × 每个指数")
    lines.append("")
    lines.append("| 方法 | 指数 | n | 命中 | 覆盖率 | Wilson 95% CI | 平均宽度(pp) | Winkler(pp) | CRPS(pp) | Brier | 对数分数 | 低波覆盖 | 中波覆盖 | 高波覆盖 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for _, r in scores.iterrows():
        lines.append(
            f"| {r['method']} | {name_map.get(r['index'], r['index'])} | {int(r['n'])} | {int(r['hits'])} "
            f"| {r['coverage']:.3f} | [{r['wilson_lo']:.3f}, {r['wilson_hi']:.3f}] "
            f"| {r['mean_width_pp']:.2f} | {r['mean_winkler_pp']:.2f} | {r['mean_crps_pp']:.2f} "
            f"| {r['mean_brier']:.3f} | {r['mean_log_loss']:.3f} "
            f"| {r['cov_low_vol']:.3f} (n={int(r['n_low_vol'])}) "
            f"| {r['cov_mid_vol']:.3f} (n={int(r['n_mid_vol'])}) "
            f"| {r['cov_high_vol']:.3f} (n={int(r['n_high_vol'])}) |"
        )
    lines.append("")
    lines.append("## 怎么读")
    lines.append("- 只看覆盖率会奖励一味加宽区间:必须同时看平均宽度、Winkler 与 CRPS。80% 名义覆盖的目标是覆盖率接近 0.80,同时宽度/Winkler/CRPS 尽量小。")
    lines.append("- Brier 低于 0.25 / 对数分数低于 0.693 才算 P(涨)模型优于永远猜 50/50。")
    lines.append("- 高波动三分位的覆盖率若系统性偏低,说明区间在波动大的日子跟不上——这是 (C) ACI 要修的问题。")
    path = outdir / "RESULTS_SUMMARY.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- 主入口
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="恒生科技/恒生指数次日预判 walk-forward 回测")
    ap.add_argument("--data", type=str, default=str(DATA), help="日收盘 CSV 路径")
    ap.add_argument("--features", type=str, default=str(FEATURES), help="可选特征 CSV 路径")
    ap.add_argument("--synthetic", type=int, default=0, help="用合成数据跑 N 天(>0 时忽略 --data)")
    ap.add_argument("--synthetic-seed", type=int, default=42)
    ap.add_argument("--warmup", type=int, default=WARMUP)
    ap.add_argument("--outdir", type=str, default=str(DEFAULT_OUT))
    ap.add_argument("--no-garch", action="store_true", help="禁用 GARCH 分量")
    ap.add_argument("--logit-refit-every", type=int, default=1, help="逻辑回归重拟合间隔(交易日)")
    ap.add_argument("--garch-refit-every", type=int, default=GARCH_REFIT_EVERY)
    ap.add_argument("--lag1", action="store_true", help="严格 15:45 敏感性:特征/波动率只用至 t-1 日收盘")
    args = ap.parse_args(argv)

    t0 = time.perf_counter()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    synthetic = args.synthetic > 0
    if synthetic:
        df = generate_synthetic(args.synthetic, seed=args.synthetic_seed)
        source_desc = f"合成数据 {args.synthetic} 天(种子 {args.synthetic_seed},恒指日波动率基准 1.0%,恒科 1.5%,相关系数 0.88)"
        features = None
        print(f"[合成数据] {args.synthetic} 天,种子 {args.synthetic_seed}")
    else:
        data_path = Path(args.data)
        if not data_path.exists():
            print(f"数据文件不存在:{data_path}")
            print("先用合成数据验证代码: python3 backtest.py --synthetic 600")
            return 2
        df = load_prices(data_path)
        features = load_features(Path(args.features))
        source_desc = f"真实数据 {data_path} (另有特征文件: {'有' if features is not None else '无'})"
        print(f"[真实数据] {len(df)} 天,{df['date'].iloc[0].date()} 至 {df['date'].iloc[-1].date()}")

    if args.lag1:
        source_desc += "；严格 15:45 敏感性：特征/波动率只用至 t-1 日收盘（日收盘数据无法区分 15:45 与 16:00，滞后一期是最保守近似）"

    detail, diag = run_backtest(
        df,
        features,
        warmup=args.warmup,
        use_garch=not args.no_garch,
        logit_refit_every=args.logit_refit_every,
        garch_refit_every=args.garch_refit_every,
        lag_features=1 if args.lag1 else 0,
    )
    scores = summarize(detail)
    elapsed = time.perf_counter() - t0

    scores_path = outdir / "scores_by_method.csv"
    detail_path = outdir / "per_prediction.csv"
    scores.to_csv(scores_path, index=False)
    detail.to_csv(detail_path, index=False)
    summary_path = write_summary(scores, diag, elapsed, outdir, source_desc, synthetic)

    print(scores.to_string(index=False))
    print(f"\n评估日:{diag['n_eval_days']}  GARCH 重拟合:{diag['garch_refits']}  "
          f"逻辑回归退回 0.5:{diag['logit_fallbacks']}")
    print(f"运行耗时:{elapsed:.1f} 秒")
    print(f"写出:{scores_path}\n写出:{detail_path}\n写出:{summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
