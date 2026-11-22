"""Rule-based cross-checks of public macro report summaries against dashboard signals.

This is a transparent keyword/indicator comparison, not an LLM reading, forecast
accuracy score, or investment recommendation.
"""
from datetime import datetime
import re
import threading
import time

# Keep aliases specific enough to avoid matching generic words such as "growth".
_ALIASES = {
    "gdp_growth": ("GDP", "国内生产总值"),
    "industrial_production": ("工业增加值", "工业生产", "工业产出"),
    "pmi_manufacturing": ("制造业PMI", "制造业采购经理指数", "PMI"),
    "pmi_non_manufacturing": ("非制造业PMI", "非制造业商务活动指数", "服务业PMI"),
    "m1_m2_gap": ("M1-M2", "M1—M2", "M1－M2", "剪刀差", "资金活化"),
    "m1_growth": ("M1", "狭义货币"),
    "m2_growth": ("M2", "广义货币"),
    "social_financing": ("新增人民币贷款", "新增信贷", "人民币贷款", "信贷投放"),
    "tsf_rolling_yoy": ("社融存量", "社会融资规模", "社融增量", "社融"),
    "shibor_overnight": ("隔夜Shibor", "隔夜利率", "银行间资金利率"),
    "bond_yield_10y": ("10年期国债收益率", "10年国债收益率", "国债收益率", "长端利率"),
    "retail_sales": ("社会消费品零售", "社零", "零售额"),
    "consumption_expenditure": ("居民消费支出", "人均消费支出"),
    "residential_income": ("居民可支配收入", "居民收入"),
    "fixed_asset_investment": ("固定资产投资", "固投"),
    "realestate_investment": ("房地产开发投资", "地产投资"),
    "house_sales_area": ("商品房销售面积", "地产销售面积", "新房销售"),
    "new_house_price": ("新建商品住宅价格", "新房价格", "房价"),
    "real_estate_dev": ("国房景气指数", "房地产景气指数"),
    "industrial_profit": ("工业企业利润", "工业利润"),
    "inventory_growth": ("产成品存货", "工业库存", "库存周期", "去库存", "补库存"),
    "cpi": ("CPI", "居民消费价格", "消费价格"),
    "ppi": ("PPI", "工业品出厂价格"),
    "unemployment": ("城镇调查失业率", "失业率", "就业数据"),
    "fiscal_expenditure": ("财政支出", "一般公共预算支出"),
    "exports_yoy": ("出口", "外需", "出口交货值"),
    "electricity": ("发电量", "用电量", "全社会用电"),
    "services_production_index": ("服务业生产指数", "服务业生产"),
    "commodity_price_index": ("大宗商品", "商品价格", "商品期货"),
    "sh_index": ("上证指数", "上证综指", "A股市场"),
    "margin_sh": ("融资余额", "两融余额"),
    "lpr": ("LPR", "贷款市场报价利率"),
    "consumer_confidence": ("消费者信心指数", "消费信心"),
}

# Raw rising is adverse for these series in the dashboard's signal convention.
_INVERTED = {"cpi", "unemployment", "lpr", "shibor_overnight", "bond_yield_10y"}
_RAW_UP = ("回升", "上升", "走高", "增加", "扩张", "加快", "上涨", "抬升", "反弹", "升至", "提高")
_RAW_DOWN = ("回落", "下降", "走低", "减少", "收缩", "放缓", "下滑", "下跌", "降至", "降低", "跌破")
_IMPROVE = ("改善", "修复", "回暖", "走强", "企稳")
_WEAKEN = ("恶化", "疲弱", "走弱", "偏弱", "承压", "低迷")
_FORECAST = ("预计", "预测", "有望", "展望", "预期", "将达", "明年", "未来", "中长期")
_NEGATORS = ("未", "不", "难以", "无法", "尚未", "并未", "没有")

_LOCK = threading.Lock()
_CACHE = {"key": None, "ts": 0.0, "result": None}
_CACHE_TTL = 4 * 60 * 60


def _indicator_index(analysis):
    out = {}
    for group in (analysis.get("indicators") or {}).values():
        for item in group or []:
            out[item.get("id")] = item
    return out


def _sentences(text):
    return [s.strip() for s in re.split(r"(?<=[。！？；;])\s*|\n+", text or "") if len(s.strip()) >= 8]


def _match_alias(metric_id, text):
    lower = text.lower()
    if metric_id == "m1_growth" and re.search(r"m1\s*[-—－]\s*m2", lower):
        return False
    if metric_id == "m2_growth" and re.search(r"m1\s*[-—－]\s*m2", lower):
        return False
    return any(alias.lower() in lower for alias in _ALIASES[metric_id])


def _term_polarity(text, terms):
    found = 0
    for term in terms:
        start = 0
        while True:
            pos = text.find(term, start)
            if pos < 0:
                break
            prefix = text[max(0, pos - 5):pos]
            negated = any(prefix.endswith(negator) for negator in _NEGATORS)
            found += -1 if negated else 1
            start = pos + len(term)
    return found


def _claim_signal(metric_id, sentence):
    """Map explicit movement language to the dashboard's own signal labels."""
    if any(word in sentence for word in _FORECAST):
        return None, "forecast"
    up = _term_polarity(sentence, _RAW_UP)
    down = _term_polarity(sentence, _RAW_DOWN)
    if up and down:
        return None, "mixed"
    if up:
        return ("deteriorating" if metric_id in _INVERTED else "improving"), "trend"
    if down:
        return ("improving" if metric_id in _INVERTED else "deteriorating"), "trend"
    if metric_id in ("pmi_manufacturing", "pmi_non_manufacturing"):
        if any(x in sentence for x in ("低于50", "跌破50", "荣枯线下", "收缩区间")):
            return "deteriorating", "threshold"
        if any(x in sentence for x in ("高于50", "站上50", "荣枯线以上", "扩张区间")):
            return "improving", "threshold"
    improve = 0 if metric_id in _INVERTED else _term_polarity(sentence, _IMPROVE)
    weaken = 0 if metric_id in _INVERTED else _term_polarity(sentence, _WEAKEN)
    if improve and weaken:
        return None, "mixed"
    if improve:
        return "improving", "tone"
    if weaken:
        return "deteriorating", "tone"
    return None, "no_direction"


def _signal_label(signal):
    return {"improving": "改善", "deteriorating": "恶化", "stable": "持平"}.get(signal, "数据不足")


def _review_one(report, indicators):
    abstract = report.get("abstract") or ""
    sentences = _sentences(abstract)
    matches = []
    for metric_id, aliases in _ALIASES.items():
        item = indicators.get(metric_id)
        if not item:
            continue
        relevant = [s for s in sentences if _match_alias(metric_id, s)]
        if not relevant:
            continue
        signal = item.get("signal")
        comparable = []
        forecasts = 0
        for sentence in relevant:
            claim, kind = _claim_signal(metric_id, sentence)
            if kind == "forecast":
                forecasts += 1
            elif claim:
                comparable.append({"claim": claim, "aligned": claim == signal if signal != "stable" else None,
                                  "text": sentence[:220], "kind": kind})
        matches.append({
            "id": metric_id, "name": item.get("name") or metric_id,
            "value": item.get("latest_value"), "unit": item.get("unit", ""),
            "date": item.get("latest_date"), "signal": signal,
            "stale": bool(item.get("stale")), "claims": comparable[:3],
            "forecast_mentions": forecasts,
        })
    if not matches:
        return None

    comparisons = [claim for match in matches if not match["stale"] for claim in match["claims"]
                   if claim["aligned"] is not None]
    aligned = sum(1 for claim in comparisons if claim["aligned"])
    conflicts = len(comparisons) - aligned
    if not comparisons:
        verdict, verdict_key = "证据不足", "insufficient"
    elif aligned and conflicts:
        verdict, verdict_key = "部分一致", "partial"
    elif aligned:
        verdict, verdict_key = "方向一致", "aligned"
    else:
        verdict, verdict_key = "方向背离", "conflict"

    title_matches = sum(1 for metric_id in matches if _match_alias(metric_id, report.get("title", "")))
    score = len(matches) * 2 + title_matches + min(len(comparisons), 3)
    return {
        "title": report.get("title", ""), "organization": report.get("organization", ""),
        "analyst": report.get("analyst", ""), "date": report.get("date", ""),
        "link": report.get("link", ""), "source": report.get("source", ""),
        "abstract": abstract[:1800], "matched_metrics": matches,
        "verdict": verdict, "verdict_key": verdict_key,
        "aligned_count": aligned, "conflict_count": conflicts,
        "comparable_count": len(comparisons), "relevance_score": score,
    }


def _build_result(reports, analysis):
    indicators = _indicator_index(analysis)
    detail_count = sum(1 for r in reports if r.get("abstract"))
    reviewed = []
    for report in reports:
        if not report.get("abstract"):
            continue
        result = _review_one(report, indicators)
        if result:
            reviewed.append(result)
    reviewed.sort(key=lambda r: (r["relevance_score"], r["date"]), reverse=True)
    selected = reviewed[:8]
    return {
        "analysis_updated_at": analysis.get("update_time"),
        "reports_updated_at": None,
        "scanned_count": len(reports), "detail_count": detail_count,
        "relevant_count": len(reviewed), "items": selected,
        "method": "规则匹配：公开核心观点 × 面板指标别名 × 系统趋势信号",
        "disclaimer": "只核对可识别的指标方向，不评价预测准确率；预测句、陈旧指标和无明确方向的句子不计入一致性。",
    }


def get_research_review_snapshot(report_snapshot, analysis):
    reports = report_snapshot.get("items") or []
    key = (report_snapshot.get("updated_at"), analysis.get("update_time"), len(reports))
    now = time.time()
    with _LOCK:
        if _CACHE["result"] is not None and _CACHE["key"] == key and now - _CACHE["ts"] < _CACHE_TTL:
            return _CACHE["result"]
        result = _build_result(reports, analysis)
        result["reports_updated_at"] = report_snapshot.get("updated_at")
        result["reviewed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _CACHE.update(key=key, ts=now, result=result)
        return result
