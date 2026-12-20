"""
指标监测 — 数据采集脚本
从 AKShare 拉取各技术指标数据，存储为 CSV 文件
动态读取 config.yaml 构建指标体系，不硬编码指标列表
"""
import os
import re
import sys
import time
import traceback
import yaml
import numpy as np
import pandas as pd
import akshare as ak
import requests
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_FILE = os.path.join(BASE_DIR, "config.yaml")
WARN_LOG = os.path.join(DATA_DIR, "fetch_warnings.json")
FETCH_ATTEMPTS = 3

# ──────────────────────────────────────────────────────────────────
#  各 AKShare 函数的精确列名映射
#  键为 akshare_func 名称，值为 {'date_col': ..., 'val_col': ...}
#  部分函数（如 non_man_pmi / fx_reserves_yearly）返回
#  "商品/日期/今值/预测值/前值" 格式的多列数据，需要精确提取。
#  对于 stock_zh_index_daily / shibor / freight_index / rmb，
#  在 create_fetch_function() 中有专门的处理逻辑，不依赖此映射。
# ──────────────────────────────────────────────────────────────────
FUNC_COLUMN_SPEC = {
    "macro_china_non_man_pmi": {
        "date_col": "商品",        # 该函数日期列名为"商品"，需在提取后重命名为"日期"
        "val_col": "今值",
    },
    "macro_china_new_financial_credit": {
        # 返回多列，保留全部
    },
    "macro_china_money_supply_em": {
        # 返回多列（M0/M1/M2），保留全部
    },
    "macro_china_consumer_confidence": {
        # 返回多列，保留全部
    },
    "macro_china_enterprise_boom_index": {
        "date_col": "季度",
        "val_col": "企业景气指数-指数",
    },
    "macro_china_fixed_asset_investment": {
        "date_col": "月份",
        "val_col": "同比增长",
    },
    "macro_china_industrial_value_added": {
        "date_col": "月份",
        "val_col": "同比增长",
    },
    "macro_china_imports_yoy": {
        "date_col": "日期",
        "val_col": "今值",
    },
    "macro_china_new_house_price": {
        "date_col": "月份",
        "val_col": "新建商品住宅价格指数-同比",
    },
    "macro_china_reserve_requirement_ratio": {
        "date_col": "公布时间",
        "val_col": "大型金融机构-调整前",
    },
    "macro_china_real_estate": {
        "date_col": "日期",
        "val_col": "最新值",
    },
    "macro_china_fx_gold_em": {
        "date_col": "月份",
        "val_col": "国家外汇储备-数值",
    },
    "index_pmi_ser_cx": {
        "date_col": "日期",
        "val_col": "服务业PMI",
    },
    "macro_china_fiscal_revenue": {
        "date_col": "月份",
        "val_col": "当月-同比增长",
    },
    "macro_china_commodity_price_index": {
        "date_col": "日期",
        "val_col": "最新值",
    },
    # 以下函数无特殊列映射，直接保留原始返回的全部列：
    #   macro_china_pmi, macro_china_gdp,
    #   macro_china_consumer_goods_retail, macro_china_society_electricity,
    #   macro_china_cpi, macro_china_ppi,
    #   macro_china_urban_unemployment, macro_china_lpr
}


def ensure_data_dir():
    """确保 data 目录存在"""
    if not os.path.exists(DATA_DIR):
        os.makedirs(DATA_DIR)


# ──────────────────────────────────────────────────────────────────
#  国家统计局通用接口辅助：同一 kind/path 只请求一次
# ──────────────────────────────────────────────────────────────────
_NBS_CACHE = {}


def _nbs_frame(kind, path):
    key = (kind, path)
    if key not in _NBS_CACHE:
        _NBS_CACHE[key] = ak.macro_china_nbs_nation(kind=kind, path=path, period="2015-")
    return _NBS_CACHE[key]


def _nbs_col_to_date(col):
    """NBS 列名 -> 日期字符串: '2026年9月' / '2026年第三季度'"""
    s = str(col).strip()
    m = re.match(r"(\d{4})年(\d{1,2})月", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-01"
    m = re.match(r"(\d{4})年第([一二三四1-4])季度", s)
    if m:
        q = {"一": 3, "二": 6, "三": 9, "四": 12,
             "1": 3, "2": 6, "3": 9, "4": 12}[m.group(2)]
        day = {3: 31, 6: 30, 9: 30, 12: 31}[q]
        return f"{m.group(1)}-{q:02d}-{day}"
    return None


def load_config():
    """加载配置文件"""
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _fetch_mof_fiscal_expenditure():
    """财政部《XX年1-N月财政收支情况》→ 一般公共预算支出累计同比（%）。"""
    hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    def _get(url):
        for _ in range(3):
            try:
                r = requests.get(url, headers=hdr, timeout=20)
                if r.status_code == 200 and len(r.content) > 2000:
                    return r
            except Exception:
                pass
            time.sleep(1.5)
        return None

    try:
        idx = _get("https://gks.mof.gov.cn/tongjishuju/")
        if idx is None:
            print("  [WARN] 财政部统计页多次请求失败")
            return None
        html = idx.content.decode("utf-8", "ignore")
        links = re.findall(r'href="([^"]+\.htm)"[^>]*>([^<]*财政收支情况[^<]*)</a>', html)
        for href, title in links[:3]:
            url = href if href.startswith("http") else "https://gks.mof.gov.cn/tongjishuju/" + href.lstrip("./")
            r = _get(url)
            if r is None:
                continue
            t = r.content.decode("utf-8", "ignore")
            t = re.sub(r"<script.*?</script>", "", t, flags=re.S)
            t = re.sub(r"<style.*?</style>", "", t, flags=re.S)
            t = re.sub(r"<[^>]+>", " ", t).replace("&nbsp;", " ")
            t = re.sub(r"\s+", " ", t)
            m = re.search(
                r"1\s*[-－—]\s*(\d{1,2})\s*月[^。]{0,60}?全国一般公共预算支出\s*[\d,]+\s*亿元"
                r"[^。]{0,10}?同比\s*(增长|下降|零增长)\s*([\d\.]+)?",
                t,
            )
            if not m:
                continue
            month = int(m.group(1))
            sign = -1.0 if m.group(2) == "下降" else 1.0
            val = float(m.group(3)) if m.group(3) else 0.0
            ym = re.match(r"(\d{4})年", title)
            if ym:
                year = int(ym.group(1))
            else:
                ym2 = re.search(r"/(\d{4})\d{2}/t\d+", url)
                year = int(ym2.group(1)) if ym2 else datetime.now().year
            return {"日期": f"{year}-{month:02d}-01", "财政支出增速": round(sign * val, 2)}
    except Exception as e:
        print(f"  [WARN] 财政部财政支出页读取失败: {e}")
    return None


def _last_date_str(path):
    """读取已有 CSV 最后一行的首列（日期），用于端点回退判断"""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            lines = [ln for ln in f.read().splitlines() if ln.strip()]
        if len(lines) < 2:
            return ""
        return lines[-1].split(",")[0].strip().strip('"')
    except Exception:
        return ""


def _log_warning(entry):
    import json
    try:
        items = []
        if os.path.exists(WARN_LOG):
            with open(WARN_LOG, "r", encoding="utf-8") as f:
                items = json.load(f) or []
        items.append(entry)
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(WARN_LOG, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def fetch_with_retry(fetch_func, attempts=FETCH_ATTEMPTS):
    """带重试的采集：空数据或异常都会重试，两次重试间隔 2 秒"""
    for attempt in range(1, attempts + 1):
        try:
            df = fetch_func()
            if df is not None and not df.empty:
                return df
            if attempt < attempts:
                print(f"  [WARN] 返回空数据（第 {attempt} 次，重试）")
        except Exception as e:
            if attempt < attempts:
                print(f"  [ERR] 采集异常（第 {attempt} 次，重试）: {e}")
            else:
                print(f"  [ERR] 采集异常: {e}")
                traceback.print_exc()
        if attempt < attempts:
            time.sleep(2)
    return None


def save_csv(df, indicator_id, date_col=None):
    """保存 DataFrame 为 CSV（data/{indicator_id}.csv），按日期排序去重"""
    if df is None or df.empty:
        print(f"  [WARN] 数据为空，跳过保存 {indicator_id}")
        return False

    # 尝试自动识别日期列
    if date_col is None:
        for col in df.columns:
            col_str = str(col)
            if any(kw in col_str for kw in [
                "日期", "时间", "date", "Date",
                "月份", "季度", "公布时间", "截止日期",
            ]):
                date_col = col
                break

    # 去重并按日期排序（保护混合类型列）
    if date_col and date_col in df.columns:
        try:
            df_before = len(df)
            df = df.drop_duplicates(subset=[date_col], keep="last")
            df = df.sort_values(date_col)
        except Exception:
            # 如果日期列类型不统一导致排序失败，至少去重
            df = df.drop_duplicates(subset=[date_col], keep="last")

    filename = f"{indicator_id}.csv"
    filepath = os.path.join(DATA_DIR, filename)
    if os.path.exists(filepath) and date_col and date_col in df.columns:
        old_last = _last_date_str(filepath)
        new_last = str(df[date_col].iloc[-1]).strip()
        if old_last and new_last and new_last < old_last:
            print(f"  [WARN] 端点回退: 新数据末日 {new_last} 早于已有 {old_last}，保留旧文件")
            _log_warning({"id": indicator_id, "name": indicator_id,
                          "old": old_last, "new": new_last})
            return True
    df.to_csv(filepath, index=False, encoding="utf-8-sig")
    print(f"  [OK] 保存 {filename} ({len(df)} 条记录)")
    return True


def _extract_date_val(df, date_col_name, val_col_name, fallback_date="日期", fallback_val=None):
    """
    从 DataFrame 中提取日期列和值列。
    优先使用指定的列名；若不存在则尝试 fallback。
    返回 (result_df, used_date_col) 或 (原始df, None) 表示提取失败。
    """
    actual_date = None
    actual_val = None

    # 定位日期列
    for candidate in [date_col_name, fallback_date]:
        if candidate and candidate in df.columns:
            actual_date = candidate
            break
    if actual_date is None:
        return df, None  # 找不到日期列，返回原始数据

    # 定位值列
    for candidate in [val_col_name, fallback_val] if fallback_val else [val_col_name]:
        if candidate and candidate in df.columns:
            actual_val = candidate
            break
    if actual_val is None:
        return df, actual_date  # 有日期但找不到值列，返回原始数据

    result = df[[actual_date, actual_val]].copy()
    result.columns = ["日期", actual_val]
    return result, "日期"


def create_fetch_function(indicator):
    """
    根据单个指标的配置动态创建采集函数。

    处理模式：
    1. stock_zh_index_daily → 股票指数日线（提取 date + close）
    2. macro_china_shibor_all → Shibor 隔夜利率（提取日期 + O/N-定盘利率）
    3. macro_china_rmb → 人民币中间价（含 fx_gold 回退）
    4. macro_china_freight_index → 货运指数（提取最后一列数值列）
    5. eastmoney_margin_balance → 沪深融资余额（东方财富两融历史，转换为亿元）
    6. 有 FUNC_COLUMN_SPEC 的通用函数 → 按映射提取
    7. 无映射的通用函数 → 保留全部列
    """
    func_name = indicator["akshare_func"]
    params = indicator.get("akshare_params", {})
    ind_id = indicator["id"]
    ind_name = indicator["name"]
    spec = FUNC_COLUMN_SPEC.get(func_name, {})
    date_col_spec = spec.get("date_col")
    val_col_spec = spec.get("val_col")

    # ── 模式 1：股票指数 ──────────────────────────────────────
    if func_name == "stock_zh_index_daily":
        symbol = params.get("symbol", "")

        def _fetch():
            try:
                df = ak.stock_zh_index_daily(symbol=symbol)
                if df is None or df.empty:
                    print(f"  [WARN] {ind_name} 返回空数据")
                    return None
                # 查找 date 列
                date_col = "date" if "date" in df.columns else df.columns[0]
                if "close" not in df.columns:
                    print(f"  [WARN] 未找到 close 列，可用列: {list(df.columns)}")
                    return df
                result = df[[date_col, "close"]].copy()
                result.columns = ["日期", "收盘价"]
                print(f"  [INFO] 获取 {ind_name} 共 {len(result)} 条日线数据")
                return result
            except Exception as e:
                print(f"  [ERR] {ind_name} 获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 2：Shibor（金十 + 东财合并，任一源停更时用另一个补齐）──
    if func_name == "macro_china_shibor":

        def _em_shibor():
            url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
            params = {
                "reportName": "RPT_IMP_INTRESTRATEN",
                "columns": "REPORT_DATE,IR_RATE",
                "filter": '(MARKET_CODE="001")(CURRENCY_CODE="CNY")(INDICATOR_ID="001")',
                "pageNumber": "1",
                "pageSize": "500",
                "sortTypes": "-1",
                "sortColumns": "REPORT_DATE",
                "source": "WEB",
                "client": "WEB",
            }
            r = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
            res = r.json().get("result") or {}
            pages = int(res.get("pages") or 1)
            rows = list(res.get("data") or [])
            for p in range(2, pages + 1):
                rp = requests.get(url, params=dict(params, pageNumber=str(p)),
                                  headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
                rows.extend((rp.json().get("result") or {}).get("data") or [])
            if not rows:
                return None
            em = pd.DataFrame(rows)[["REPORT_DATE", "IR_RATE"]].copy()
            em.columns = ["日期", "隔夜Shibor"]
            em["日期"] = pd.to_datetime(em["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
            em["隔夜Shibor"] = pd.to_numeric(em["隔夜Shibor"], errors="coerce")
            return em.dropna().drop_duplicates("日期", keep="last").sort_values("日期")

        def _fetch():
            primary = None
            try:
                df = ak.macro_china_shibor() if hasattr(ak, "macro_china_shibor") else ak.macro_china_shibor_all()
                if df is not None and not df.empty:
                    date_col_name = "日期"
                    val_col_name = "O/N-定价"
                    if date_col_name in df.columns and val_col_name in df.columns:
                        primary = df[[date_col_name, val_col_name]].copy()
                        primary.columns = ["日期", "隔夜Shibor"]
                    else:
                        on_col = None
                        for col in df.columns:
                            col_s = str(col)
                            if "ON" in col_s.upper() or "O/N" in col_s or "隔夜" in col_s or "定价" in col_s:
                                on_col = col
                                break
                        if on_col:
                            d_col = "日期" if "日期" in df.columns else df.columns[0]
                            primary = df[[d_col, on_col]].copy()
                            primary.columns = ["日期", "隔夜Shibor"]
            except Exception as e:
                print(f"  [WARN] 金十 Shibor 源失败: {e}")

            em = None
            try:
                em = _em_shibor()
            except Exception as e:
                print(f"  [WARN] 东财 Shibor 备用源失败: {e}")

            if primary is None and em is None:
                print("  [ERR] Shibor 获取失败（金十与东财均无数据）")
                return None
            if primary is None:
                out = em
            elif em is None or em.empty:
                out = primary
            else:
                merged = pd.concat([primary, em], ignore_index=True)
                merged["日期"] = pd.to_datetime(merged["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
                merged["隔夜Shibor"] = pd.to_numeric(merged["隔夜Shibor"], errors="coerce")
                out = merged.dropna().drop_duplicates(subset=["日期"], keep="last")
            out = out.dropna().sort_values("日期")
            print(f"  [INFO] 获取 Shibor 共 {len(out)} 条数据（至 {out['日期'].iloc[-1]}）")
            return out
        return _fetch

    # ── 模式 3：RMB 中间价（含 fx_gold 回退）─────────────────
    if func_name == "macro_china_rmb":

        def _fetch():
            try:
                df = ak.macro_china_rmb()
                if df is not None and not df.empty:
                    # 尝试提取 美元/人民币_中间价
                    date_col = "日期"
                    val_col = "美元/人民币_中间价"
                    if date_col in df.columns and val_col in df.columns:
                        result = df[[date_col, val_col]].copy()
                        result.columns = ["日期", "人民币中间价"]
                        print(f"  [INFO] 获取人民币中间价共 {len(result)} 条数据")
                        return result
                    # 模糊查找中间价列
                    for col in df.columns:
                        if "中间价" in str(col) or "人民币" in str(col):
                            d_c = "日期" if "日期" in df.columns else df.columns[0]
                            result = df[[d_c, col]].copy()
                            result.columns = ["日期", "人民币中间价"]
                            print(f"  [INFO] 获取人民币中间价共 {len(result)} 条数据")
                            return result
                    print(f"  [WARN] 未找到中间价列，返回全部列: {list(df.columns)}")
                    return df
            except Exception as e:
                print(f"  [WARN] macro_china_rmb 调用失败 ({e})")
                print(f"  [INFO] 尝试使用 macro_china_fx_gold 作为替代数据源")
            # 回退到 fx_gold
            try:
                df = ak.macro_china_fx_gold()
                if df is not None and not df.empty:
                    date_col = "日期"
                    val_col = "今值"
                    if date_col in df.columns and val_col in df.columns:
                        result = df[[date_col, val_col]].copy()
                        result.columns = ["日期", "人民币中间价"]
                        print(f"  [INFO] (fx_gold 回退) 共 {len(result)} 条数据")
                        return result
                    return df
            except Exception as e2:
                print(f"  [ERR] macro_china_fx_gold 也失败: {e2}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 4：货运指数 ──────────────────────────────────────
    if func_name == "macro_china_freight_index":

        def _fetch():
            try:
                df = ak.macro_china_freight_index()
                if df is None or df.empty:
                    print(f"  [WARN] 货运指数返回空数据")
                    return None
                # 第一列是日期（通常叫"截止日期"）
                date_col = df.columns[0]
                # 取最后一个数值列作为指数值
                numeric_cols = df.select_dtypes(include=["number"]).columns.tolist()
                if numeric_cols:
                    val_col = numeric_cols[-1]
                    result = df[[date_col, val_col]].copy()
                    result.columns = ["日期", "货运指数"]
                    print(f"  [INFO] 获取货运指数共 {len(result)} 条（列: {val_col}）")
                    return result
                print(f"  [WARN] 无数值列，返回全部列: {list(df.columns)}")
                return df
            except Exception as e:
                print(f"  [ERR] 货运指数获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 5：沪深融资余额（东方财富两融历史）───────────────
    if func_name == "eastmoney_margin_balance":

        def _fetch():
            try:
                url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
                rows = []
                page, pages = 1, 1
                while page <= pages:
                    payload = requests.get(url, params={
                        "reportName": "RPTA_RZRQ_LSHJ",
                        "columns": "DIM_DATE,RZYE",
                        "source": "WEB",
                        "client": "WEB",
                        "sortColumns": "DIM_DATE",
                        "sortTypes": "1",
                        "pageSize": "500",
                        "pageNumber": str(page),
                    }, timeout=20).json()
                    result = payload.get("result") or {}
                    rows.extend(result.get("data") or [])
                    pages = result.get("pages") or 1
                    page += 1
                if not rows:
                    print(f"  [WARN] {ind_name} 返回空数据")
                    return None
                raw = pd.DataFrame(rows)
                out = pd.DataFrame({
                    "日期": pd.to_datetime(raw["DIM_DATE"]).dt.strftime("%Y-%m-%d"),
                    ind_name: (pd.to_numeric(raw["RZYE"], errors="coerce") / 1e8).round(2),
                }).dropna()
                out = out.sort_values("日期").drop_duplicates("日期", keep="last")
                print(f"  [INFO] 获取 {ind_name} 共 {len(out)} 条（{out.iloc[0,0]} ~ {out.iloc[-1,0]}，亿元）")
                return out
            except Exception as e:
                print(f"  [ERR] {ind_name} 获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 6：中证商品期货指数 ────────────────────────────
    if func_name == "futures_index_ccidx":

        def _fetch():
            try:
                df = ak.futures_index_ccidx()
                if df is None or df.empty:
                    print(f"  [WARN] 中证商品期货指数返回空数据")
                    return None
                # 列索引: [4]=日期, [14]=收盘点位
                date_col = "日期"
                close_col = "收盘点位"
                if date_col not in df.columns:
                    # fallback to index
                    date_col = df.columns[4]
                if close_col not in df.columns:
                    close_col = df.columns[14]
                result = df[[date_col, close_col]].copy()
                result.columns = ["日期", "中证商品期货指数"]
                print(f"  [INFO] 获取中证商品期货指数共 {len(result)} 条数据（日期范围: {result.iloc[0,0]} ~ {result.iloc[-1,0]}）")
                return result
            except Exception as e:
                print(f"  [ERR] 中证商品期货指数获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 6.5：海关进出口（出口增速/贸易差额共用）──────────
    if func_name == "macro_china_customs_trade":

        def _fetch():
            try:
                df = ak.macro_china_customs_trade()
                if df is None or df.empty:
                    print(f"  [WARN] {ind_name} 返回空数据")
                    return None
                if ind_id == "exports_yoy":
                    # 出口增速：当月出口额-同比增长
                    result = _extract_date_val(df, "月份", "当月出口额-同比增长")
                    if result[1] is not None:
                        out = result[0].copy()
                        out.columns = ["日期", "出口增速"]
                        print(f"  [INFO] 获取出口增速共 {len(out)} 条数据")
                        return out
                elif ind_id == "trade_balance":
                    # 贸易差额 = 当月出口额 - 当月进口额（千美元→亿美元）
                    if "当月出口额-金额" in df.columns and "当月进口额-金额" in df.columns:
                        out = df[["月份", "当月出口额-金额", "当月进口额-金额"]].copy()
                        out["贸易差额"] = ((out["当月出口额-金额"] - out["当月进口额-金额"]) / 100000).round(2)
                        out = out[["月份", "贸易差额"]].copy()
                        out.columns = ["日期", "贸易差额"]
                        print(f"  [INFO] 获取贸易差额共 {len(out)} 条数据")
                        return out
                print(f"  [WARN] {ind_name} 未匹配处理逻辑，返回全部列: {list(df.columns)}")
                return df
            except Exception as e:
                print(f"  [ERR] {ind_name} 获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 9：全社会用电量（累计值 → 当月同比）────────────
    if func_name == "macro_china_society_electricity":

        def _fetch():
            try:
                df = ak.macro_china_society_electricity()
                if df is None or df.empty:
                    print(f"  [WARN] 全社会用电量返回空数据")
                    return None
                parts = df["统计时间"].astype(str).str.split(".", expand=True)
                d = pd.DataFrame({
                    "year": pd.to_numeric(parts[0], errors="coerce"),
                    "month": pd.to_numeric(parts[1], errors="coerce"),
                    "cum": pd.to_numeric(df["全社会用电量"], errors="coerce"),
                }).dropna(subset=["year", "month", "cum"]).sort_values(["year", "month"])
                prev_cum = d["cum"].shift(1)
                same_year = d["year"] == d["year"].shift(1)
                # 当年首条记录本身即当期累计（1-2月合并发布）
                d["monthly"] = d["cum"] - np.where(same_year, prev_cum, 0.0)
                d["ym"] = d["year"].astype(int) * 100 + d["month"].astype(int)
                ly = d[["ym", "monthly"]].rename(columns={"monthly": "monthly_ly"}).copy()
                ly["ym"] = ly["ym"] + 100
                m = d.merge(ly, on="ym", how="left")
                m["yoy"] = (m["monthly"] / m["monthly_ly"] - 1) * 100
                m = m.dropna(subset=["yoy"]).reset_index(drop=True)
                out = pd.DataFrame({
                    "日期": m["year"].astype(int).astype(str) + "-"
                            + m["month"].astype(int).astype(str).str.zfill(2) + "-01",
                    "用电量当月同比": m["yoy"].round(2),
                })
                print(f"  [INFO] 用电量当月同比共 {len(out)} 条（{out.iloc[0,0]} ~ {out.iloc[-1,0]}）")
                return out
            except Exception as e:
                print(f"  [ERR] 用电量获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 10：固定资产投资（当月值 → 当月同比）───────────
    if func_name == "macro_china_fixed_asset_investment":

        def _fetch():
            try:
                df = ak.macro_china_fixed_asset_investment()
                if df is None or df.empty:
                    print(f"  [WARN] 固定资产投资返回空数据")
                    return None
                parts = df["月份"].astype(str).str.extract(r"(\d{4})年(\d{2})月份")
                d = pd.DataFrame({
                    "year": pd.to_numeric(parts[0], errors="coerce"),
                    "month": pd.to_numeric(parts[1], errors="coerce"),
                    "monthly": pd.to_numeric(df["当月"], errors="coerce"),
                }).dropna(subset=["year", "month"]).sort_values(["year", "month"])
                d["ym"] = d["year"].astype(int) * 100 + d["month"].astype(int)
                ly = d[["ym", "monthly"]].rename(columns={"monthly": "monthly_ly"}).copy()
                ly["ym"] = ly["ym"] + 100
                m = d.merge(ly, on="ym", how="left").dropna(subset=["monthly", "monthly_ly"])
                m["yoy"] = (m["monthly"] / m["monthly_ly"] - 1) * 100
                m = m.reset_index(drop=True)
                out = pd.DataFrame({
                    "日期": m["year"].astype(int).astype(str) + "-"
                            + m["month"].astype(int).astype(str).str.zfill(2) + "-01",
                    "固定资产投资当月同比": m["yoy"].round(2),
                })
                print(f"  [INFO] 固投当月同比共 {len(out)} 条（{out.iloc[0,0]} ~ {out.iloc[-1,0]}）")
                return out
            except Exception as e:
                print(f"  [ERR] 固定资产投资获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 中债10年期国债收益率曲线：按小于一年的窗口分段拉取 ──
    if func_name == "bond_china_yield":

        def _fetch():
            end = datetime.now().date()
            existing_path = os.path.join(DATA_DIR, f"{ind_id}.csv")
            existing = None
            start = end - timedelta(days=5 * 365)
            if os.path.isfile(existing_path):
                try:
                    existing = pd.read_csv(existing_path, encoding="utf-8-sig")
                    if "日期" in existing.columns and not existing.empty:
                        existing["日期"] = pd.to_datetime(existing["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
                        existing = existing.dropna(subset=["日期"])
                        last_date = pd.to_datetime(existing["日期"], errors="coerce").max()
                        if pd.notna(last_date):
                            start = max(end - timedelta(days=350), last_date.date() - timedelta(days=7))
                except Exception as e:
                    print(f"  [WARN] 旧国债收益率历史读取失败，将重新拉取近五年: {e}")
            cursor = start
            frames = []
            while cursor <= end:
                chunk_end = min(cursor + timedelta(days=350), end)
                try:
                    df = ak.bond_china_yield(
                        start_date=cursor.strftime("%Y%m%d"),
                        end_date=chunk_end.strftime("%Y%m%d"),
                    )
                    if df is not None and not df.empty and {"曲线名称", "日期", "10年"}.issubset(df.columns):
                        gov = df[df["曲线名称"].astype(str).eq("中债国债收益率曲线")][["日期", "10年"]].copy()
                        gov.columns = ["日期", "10年国债收益率"]
                        gov["日期"] = pd.to_datetime(gov["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
                        gov["10年国债收益率"] = pd.to_numeric(gov["10年国债收益率"], errors="coerce")
                        frames.append(gov.dropna())
                    else:
                        print(f"  [WARN] 中债收益率曲线返回异常: {list(df.columns) if df is not None else None}")
                except Exception as e:
                    print(f"  [WARN] 中债收益率区间 {cursor} 至 {chunk_end} 获取失败: {e}")
                cursor = chunk_end + timedelta(days=1)

            if not frames:
                # Secondary source if the ChinaBond endpoint is temporarily unavailable.
                try:
                    df = ak.bond_zh_us_yield_em()
                    date_col = next((c for c in df.columns if "日期" in str(c)), None) if df is not None else None
                    value_col = next((c for c in (df.columns if df is not None else []) if "中国国债收益率10年" in str(c)), None)
                    if date_col and value_col:
                        fallback = df[[date_col, value_col]].copy()
                        fallback.columns = ["日期", "10年国债收益率"]
                        fallback["日期"] = pd.to_datetime(fallback["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
                        frames.append(fallback.dropna())
                except Exception as e:
                    print(f"  [WARN] 备用国债收益率源也不可用: {e}")
            if not frames:
                return None

            out = pd.concat(frames, ignore_index=True)
            if existing is not None:
                out = pd.concat([existing, out], ignore_index=True)
            out = out.drop_duplicates(subset=["日期"], keep="last").sort_values("日期")
            print(f"  [INFO] 获取中债10年国债收益率 {len(out)} 条")
            return out
        return _fetch

    # ── 兼容旧配置：10 年期国债收益率 ─────────────────────────
    if func_name == "bond_zh_us_yield_em":

        def _fetch():
            try:
                df = ak.bond_zh_us_yield_em()
                col = "中国国债收益率10年"
                if df is None or df.empty or col not in df.columns:
                    print(f"  [WARN] 国债收益率返回异常，列: {list(df.columns) if df is not None else None}")
                    return None
                out = df[["日期", col]].dropna().copy()
                out.columns = ["日期", "10年国债收益率"]
                out["日期"] = pd.to_datetime(out["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
                out = out.dropna(subset=["日期"])
                print(f"  [INFO] 获取10年国债收益率共 {len(out)} 条数据")
                return out
            except Exception as e:
                print(f"  [ERR] 国债收益率获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 12：社融滚动12个月增量同比（商务部历史 + 央行统计表最新）──
    if func_name == "macro_china_social_financing":

        def _fetch():
            parts = []
            try:
                df = ak.macro_china_social_financing()
                if df is not None and not df.empty:
                    d0 = pd.DataFrame({
                        "月份": df["月份"].astype(str),
                        "inc": pd.to_numeric(df["社会融资规模增量"], errors="coerce"),
                    }).dropna()
                    if not d0.empty:
                        parts.append(d0)
                        print(f"  [INFO] 商务部社融数据 {len(d0)} 条（至 {d0['月份'].iloc[-1]}）")
            except Exception as e:
                print(f"  [WARN] 商务部社融源失败: {e}")

            # 人民银行《社会融资规模增量统计表》（当年各月，含最新月份）
            try:
                hdr = {"User-Agent": "Mozilla/5.0"}
                cur_year = datetime.now().year
                for y in (cur_year, cur_year - 1):
                    try:
                        idx_url = f"https://www.pbc.gov.cn/diaochatongjisi/116219/116319/{y}ntjsj/shrzgm/index.html"
                        r = requests.get(idx_url, headers=hdr, timeout=20)
                        html_idx = r.content.decode("utf-8", "ignore")
                        pos = html_idx.find("社会融资规模增量统计表")
                        if pos < 0:
                            continue
                        mm = re.search(r'href="([^"]+\.htm)"', html_idx[pos:pos + 2000])
                        if not mm:
                            continue
                        link = mm.group(1)
                        tab_url = link if link.startswith("http") else "https://www.pbc.gov.cn" + link
                        rt = requests.get(tab_url, headers=hdr, timeout=20)
                        html_tab = rt.content.decode("gb18030", "ignore")
                        rows = []
                        for tr in re.findall(r"<tr.*?</tr>", html_tab, re.S):
                            cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).replace("&nbsp;", " ").strip()
                                     for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
                            if cells and re.match(r"20\d{2}\.\d{2}$", cells[0] or "") and len(cells) > 1:
                                v = pd.to_numeric(cells[1].replace(",", ""), errors="coerce")
                                if pd.notna(v):
                                    rows.append({"月份": cells[0].replace(".", ""), "inc": float(v)})
                        if rows:
                            d1 = pd.DataFrame(rows)
                            parts.append(d1)
                            print(f"  [INFO] 人民银行社融增量统计表 {len(d1)} 条（至 {d1['月份'].iloc[-1]}）")
                            break
                    except Exception as e_y:
                        print(f"  [WARN] 人民银行 {y} 年社融页失败: {e_y}")
            except Exception as e:
                print(f"  [WARN] 人民银行社融补充失败: {e}")

            cache_path = os.path.join(DATA_DIR, "tsf_increment_cache.csv")
            if not parts and os.path.isfile(cache_path):
                try:
                    c = pd.read_csv(cache_path, dtype={"月份": str})
                    if not c.empty:
                        parts.append(c)
                        print(f"  [WARN] 社融源均失败，沿用本地缓存 {len(c)} 条")
                except Exception as e:
                    print(f"  [WARN] 社融缓存读取失败: {e}")

            if not parts:
                print("  [ERR] 社融数据获取失败（商务部/人民银行/缓存均不可用）")
                return None

            raw = pd.concat(parts, ignore_index=True)
            raw["月份"] = raw["月份"].astype(str).str.replace(r"\D", "", regex=True).str.zfill(6)
            raw["inc"] = pd.to_numeric(raw["inc"], errors="coerce")
            raw = raw.dropna().drop_duplicates(subset=["月份"], keep="last").sort_values("月份")
            try:
                raw.to_csv(cache_path, index=False, encoding="utf-8-sig")
            except Exception as e:
                print(f"  [WARN] 社融月度增量缓存写入失败: {e}")

            d = pd.DataFrame({
                "year": pd.to_numeric(raw["月份"].str[:4], errors="coerce"),
                "month": pd.to_numeric(raw["月份"].str[4:6], errors="coerce"),
                "inc": raw["inc"].values,
            }).dropna(subset=["year", "month", "inc"]).sort_values(["year", "month"])
            d["roll12"] = d["inc"].rolling(12, min_periods=12).sum()
            d["yoy"] = (d["roll12"] / d["roll12"].shift(12) - 1) * 100
            m = d.dropna(subset=["yoy"]).reset_index(drop=True)
            if m.empty:
                print("  [WARN] 社融滚动同比计算后为空")
                return None
            out = pd.DataFrame({
                "日期": m["year"].astype(int).astype(str) + "-"
                        + m["month"].astype(int).astype(str).str.zfill(2) + "-01",
                "社融滚动增量同比": m["yoy"].round(2),
            })
            print(f"  [INFO] 社融滚动增量同比共 {len(out)} 条（{out.iloc[0,0]} ~ {out.iloc[-1,0]}）")
            return out
        return _fetch

    # ── 模式 13：70城房价（按城市取均值）─────────────────────
    if func_name == "macro_china_new_house_price":

        def _fetch():
            try:
                df = ak.macro_china_new_house_price()
                col = "新建商品住宅价格指数-同比"
                if df is None or df.empty or col not in df.columns:
                    print(f"  [WARN] 房价数据异常，列: {list(df.columns) if df is not None else None}")
                    return None
                d = df[["日期", col]].copy()
                d[col] = pd.to_numeric(d[col], errors="coerce")
                d = d.dropna(subset=[col])
                g = d.groupby("日期", as_index=False)[col].mean().sort_values("日期")
                g.columns = ["日期", "新建住宅价格指数同比"]
                g.iloc[:, 1] = g.iloc[:, 1].round(2)
                print(f"  [INFO] 70城房价均值共 {len(g)} 条（{g.iloc[0,0]} ~ {g.iloc[-1,0]}）")
                return g
            except Exception as e:
                print(f"  [ERR] 房价数据获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 14：国家统计局通用接口（按行名取指标）───────────
    if func_name == "macro_china_nbs_nation":
        kind = params.get("kind", "月度数据")
        path = params.get("path", "")
        row = params.get("row", "")

        def _fetch():
            try:
                df = _nbs_frame(kind, path)
                if df is None or df.empty:
                    print(f"  [WARN] {ind_name} NBS 返回空数据")
                    return None
                if row not in df.index:
                    print(f"  [WARN] {ind_name} 未找到行 '{row}'，可用行示例: {list(df.index)[:10]}")
                    return None
                pts = []
                for col, val in df.loc[row].items():
                    d = _nbs_col_to_date(col)
                    v = pd.to_numeric(val, errors="coerce")
                    if d and pd.notna(v):
                        pts.append((d, float(v)))
                if not pts:
                    print(f"  [WARN] {ind_name} 无可解析数据")
                    return None
                out = pd.DataFrame(pts, columns=["日期", ind_name])
                out = out.sort_values("日期").drop_duplicates("日期", keep="last")
                if ind_id == "fiscal_expenditure":
                    mof = _fetch_mof_fiscal_expenditure()
                    if mof:
                        nbs_last = str(out["日期"].max()) if not out.empty else ""
                        if mof["日期"] > nbs_last:
                            out = pd.concat([out, pd.DataFrame([mof])], ignore_index=True)
                            out = out.sort_values("日期").drop_duplicates("日期", keep="last")
                            print(f"  [INFO] 财政部补充 {mof['日期']} 财政支出增速 {mof[ind_name]}%")
                        else:
                            print(f"  [INFO] 财政部最新 {mof['日期']} 不晚于 NBS，无需补充")
                print(f"  [INFO] 获取 {ind_name} 共 {len(out)} 条（{out.iloc[0,0]} ~ {out.iloc[-1,0]}）")
                return out
            except Exception as e:
                print(f"  [ERR] {ind_name} NBS 获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 16：货币供应分项（M1 / M1-M2 剪刀差）────────────
    if func_name == "macro_china_money_supply_em":

        def _fetch():
            try:
                if hasattr(ak, "macro_china_money_supply"):
                    df = ak.macro_china_money_supply()
                else:
                    df = ak.macro_china_money_supply_em()
                m1 = pd.to_numeric(df["货币(M1)-同比增长"], errors="coerce")
                m2 = pd.to_numeric(df["货币和准货币(M2)-同比增长"], errors="coerce")
                if ind_id == "m2_growth":
                    vals = m2
                elif ind_id == "m1_growth":
                    vals = m1
                else:
                    vals = (m1 - m2).round(2)
                out = pd.DataFrame({"日期": df["月份"].values, ind_name: vals.values})
                out = out.dropna(subset=[ind_name])
                print(f"  [INFO] 获取 {ind_name} 共 {len(out)} 条数据")
                return out
            except Exception as e:
                print(f"  [ERR] {ind_name} 获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 17：官方非制造业 PMI ────────────────────────────
    if func_name == "macro_china_pmi" and ind_id == "pmi_non_manufacturing":

        def _fetch():
            try:
                df = ak.macro_china_pmi()
                out = df[["月份", "非制造业-指数"]].copy()
                out.columns = ["日期", ind_name]
                out[ind_name] = pd.to_numeric(out[ind_name], errors="coerce")
                out = out.dropna(subset=[ind_name])
                print(f"  [INFO] 获取 {ind_name} 共 {len(out)} 条数据")
                return out
            except Exception as e:
                print(f"  [ERR] {ind_name} 获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 19：PPI-CPI 剪刀差（由已有 CPI/PPI 文件派生）────
    if func_name == "derived_ppi_cpi_gap":
        def _fetch():
            try:
                cpi_path = os.path.join(DATA_DIR, "cpi.csv")
                ppi_path = os.path.join(DATA_DIR, "ppi.csv")
                if not (os.path.exists(cpi_path) and os.path.exists(ppi_path)):
                    print(f"  [WARN] 缺少 cpi.csv 或 ppi.csv，无法派生剪刀差")
                    return None
                c = pd.read_csv(cpi_path, encoding="utf-8-sig")
                p2 = pd.read_csv(ppi_path, encoding="utf-8-sig")
                def to_ym(series):
                    t = series.astype(str).str.extract(r"(\d{4})年(\d{1,2})月")
                    return t[0] + "-" + t[1].str.zfill(2)
                c["ym"] = to_ym(c["月份"])
                p2["ym"] = to_ym(p2["月份"])
                c["cpi"] = pd.to_numeric(c["全国-同比增长"], errors="coerce")
                p2["ppi"] = pd.to_numeric(p2["当月同比增长"], errors="coerce")
                m = c[["ym", "cpi"]].merge(p2[["ym", "ppi"]], on="ym", how="inner").dropna()
                if m.empty:
                    print(f"  [WARN] CPI 与 PPI 无共同月份")
                    return None
                m["gap"] = (m["ppi"] - m["cpi"]).round(2)
                out = pd.DataFrame({"日期": (m["ym"] + "-01").values, ind_name: m["gap"].values})
                out = out.sort_values("日期").drop_duplicates("日期", keep="last")
                print(f"  [INFO] {ind_name} 共 {len(out)} 条（{out.iloc[0,0]} ~ {out.iloc[-1,0]}）")
                return out
            except Exception as e:
                print(f"  [ERR] {ind_name} 派生失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 财新服务业PMI：优先财新数据接口，不可达时沿用本地缓存 ──
    if func_name == "index_pmi_ser_cx":

        def _fetch():
            try:
                df = ak.index_pmi_ser_cx()
                if df is not None and not df.empty and {"日期", "服务业PMI"}.issubset(df.columns):
                    out = df[["日期", "服务业PMI"]].copy()
                    out.columns = ["日期", ind_name]
                    out["日期"] = pd.to_datetime(out["日期"], errors="coerce").dt.strftime("%Y-%m-%d")
                    out[ind_name] = pd.to_numeric(out[ind_name], errors="coerce")
                    out = out.dropna().sort_values("日期")
                    if len(out):
                        print(f"  [INFO] 获取 {ind_name} 共 {len(out)} 条数据")
                        return out
            except Exception as e:
                print(f"  [WARN] {ind_name} 财新数据接口不可达: {type(e).__name__}: {str(e)[:120]}")
            cached_path = os.path.join(DATA_DIR, f"{ind_id}.csv")
            if os.path.isfile(cached_path):
                try:
                    cached = pd.read_csv(cached_path, encoding="utf-8-sig")
                    if not cached.empty:
                        print(f"  [WARN] {ind_name} 沿用本地缓存历史 {len(cached)} 条（财新接口暂不可达）")
                        return cached
                except Exception as e2:
                    print(f"  [ERR] {ind_name} 本地缓存读取失败: {e2}")
            return None
        return _fetch

    # ── 模式 7：有列名映射的通用函数 ──────────────────────────
    if date_col_spec and val_col_spec:

        def _fetch():
            try:
                fetch_func = getattr(ak, func_name)
                df = fetch_func()
                if df is None or df.empty:
                    print(f"  [WARN] {ind_name} 返回空数据")
                    return None
                result, used_date = _extract_date_val(
                    df, date_col_spec, val_col_spec
                )
                if used_date is not None:
                    # 提取成功，重命名值列
                    cols = list(result.columns)
                    cols[-1] = ind_name
                    result.columns = cols
                    print(f"  [INFO] 获取 {ind_name} 共 {len(result)} 条数据")
                    return result
                else:
                    # 列名不匹配，输出提示并返回全部列
                    print(f"  [WARN] {ind_name} 列名不匹配: 期望 {date_col_spec}/{val_col_spec}")
                    print(f"         实际列: {list(df.columns)}，返回全部列")
                    return df
            except AttributeError:
                print(f"  [ERR] akshare 中未找到函数: {func_name}")
            except Exception as e:
                print(f"  [ERR] {ind_name} 获取失败: {e}")
                traceback.print_exc()
            return None
        return _fetch

    # ── 模式 8：无映射的通用函数（保留全部列）───────────────
    def _fetch():
        try:
            fetch_func = getattr(ak, func_name)
            df = fetch_func()
            if df is not None and not df.empty:
                print(f"  [INFO] 获取 {ind_name} 共 {len(df)} 条数据")
            return df
        except AttributeError:
            print(f"  [ERR] akshare 中未找到函数: {func_name}")
        except Exception as e:
            print(f"  [ERR] {ind_name} 获取失败: {e}")
            traceback.print_exc()
        return None
    return _fetch


def build_fetch_map(config):
    """从配置文件动态构建 FETCH_MAP（indicator_id → callable）"""
    fetch_map = {}
    for category, indicators in config.get("indicators", {}).items():
        for ind in indicators:
            ind_id = ind["id"]
            fetch_map[ind_id] = create_fetch_function(ind)
    return fetch_map


def fetch_all():
    """采集所有指标数据"""
    config = load_config()
    ensure_data_dir()

    fetch_map = build_fetch_map(config)

    results = {"success": [], "failed": []}

    for category, indicators in config.get("indicators", {}).items():
        print(f"\n{'='*50}")
        print(f"  [{category}] 类别")
        print(f"{'='*50}")

        for ind in indicators:
            ind_id = ind["id"]
            name = ind["name"]
            print(f"\n>> 采集: {name} ({ind_id})")

            fetch_func = fetch_map.get(ind_id)
            if fetch_func is None:
                print(f"  [SKIP] 未配置采集函数")
                results["failed"].append(ind_id)
                continue

            df = fetch_with_retry(fetch_func)

            if df is not None and not df.empty:
                if save_csv(df, ind_id):
                    results["success"].append(ind_id)
                else:
                    results["failed"].append(ind_id)
            else:
                print(f"  [ERR] 重试 {FETCH_ATTEMPTS} 次仍失败")
                results["failed"].append(ind_id)

    # ── 汇总 ──────────────────────────────────────────────────
    n_total = len(results["success"]) + len(results["failed"])
    print(f"\n{'='*50}")
    print(f"  采集完成: {len(results['success'])}/{n_total} 成功, "
          f"{len(results['failed'])} 失败")
    if results["failed"]:
        print(f"  失败项: {', '.join(results['failed'])}")
    print(f"{'='*50}")

    # 写入元数据
    meta = {
        "last_update": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "success_count": len(results["success"]),
        "failed_count": len(results["failed"]),
        "failed_items": results["failed"],
    }
    meta_path = os.path.join(DATA_DIR, "meta.yaml")
    with open(meta_path, "w", encoding="utf-8") as f:
        yaml.dump(meta, f, allow_unicode=True)
    print(f"\n  元数据已保存到 {meta_path}")

    return results


if __name__ == "__main__":
    fetch_all()
