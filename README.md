# HAPPY

**H**ome **A**I **P**latform with **Py**thon

- [x] [通过 Astrbot 推送消息](./tools/astrbot.py)
- [x] [调用 LLM 对话](./tools/llm.py)
- [x] [和风天气 API](./tools/qweather.py)

## 定时任务

```sh
# 自动安装定时任务
bash cron/install_cron.sh
```

- [x] [安装](./cron/install_cron.sh)
- [x] [骑行建议](./cron/cycling_tips.py)
- [x] [和风天气](./cron/qweather.py)
- [x] [黄金](./cron/gold.py)
- [x] [基金](./cron/fund.py)
- [x] [汇率](./cron/fx.py)

## Web 数据看板与 API

Web 服务读取定时任务写入 PostgreSQL 的数据，提供天气、外汇、基金和黄金看板。  
配置 `.env` 中的 `DATABASE_URL` 后启动：

```sh
uv run uvicorn web.app:app --host 0.0.0.0 --port 8000 --reload
```

页面入口：

| 页面 | 地址 | 数据来源 |
| --- | --- | --- |
| 天气与空气质量 | <http://localhost:8000/weather> | `cron/qweather.py` |
| 外汇实时牌价 | <http://localhost:8000/fx> | `cron/fx.py` |
| 基金净值 | <http://localhost:8000/fund> | `cron/fund.py` |
| 贵金属实时行情 | <http://localhost:8000/gold> | `cron/gold.py` |
| OpenAPI 文档 | <http://localhost:8000/docs> | FastAPI 自动生成 |

外汇和贵金属页面展示全部品种的最新行情及所选品种的历史曲线；基金页面展示每只基金的最新净值及最近 30 天净值曲线。  
黄金、外汇、基金页面均支持日 K 线，折线图默认展示最近 30 天 / 近 1 月。  
贵金属行情中 `AGTD` 为白银，单位是元/千克；其他品种为黄金，单位是元/克。  
页面使用 Vue 3 与 ECharts CDN，浏览器需要能访问 jsDelivr。

### 行情与统计 API

| 接口 | 说明 |
| --- | --- |
| `GET /meta/ranges` | 各数据表（天气、空气、外汇、黄金、基金）的最早/最新时间与总记录数 |
| `GET /assets/{filename}` | 白名单静态资源（`theme.css`、`common.js`、立绘图片） |
| `GET /weather/history` | 天气历史区间（支持 `days` 或 `start_date`/`end_date`，自动按本地时区降采样并返回区间统计） |
| `GET /air/history` | 空气质量历史区间（支持自动降采样、优良率与首要污染物统计） |
| `GET /fx/overview` | 全部币种最新牌价、上一交易日收盘涨跌与点差 |
| `GET /fx/history` | 外汇历史区间；支持单币种统计或逗号分隔的多币种对比 |
| `GET /fx/daily` | 外汇按交易日聚合的 OHLC 日 K 线数据 |
| `GET /fx/now` | 每个币种的最新牌价；传 `code` 时返回该币种单条数据 |
| `GET /fx/today` | 当天全部外汇牌价；支持 `code` 过滤 |
| `GET /gold/overview` | 全部贵金属最新价、上一交易日收盘、当日高低价及可选持仓盈亏 |
| `GET /gold/history` | 贵金属历史区间（支持自动降采样、振幅统计与持仓盈亏序列） |
| `GET /gold/daily` | 贵金属按交易日聚合的 OHLC 日 K 线数据 |
| `GET /gold/now` | 每个贵金属品种的最新价格；传 `code` 时返回该品种单条数据 |
| `GET /gold/today` | 当天全部贵金属价格；支持 `code` 过滤 |
| `GET /fund/overview` | 全部基金最新净值、日涨跌、近 7/30/90 日与今年以来收益率及可选持仓盈亏 |
| `GET /fund/history` | 基金历史区间；支持单基金收益率/最大回撤统计或逗号分隔的多基金对比 |
| `GET /fund/daily` | 基金按交易日生成的净值 OHLC 日 K 线数据 |
| `GET /fund/now` | 每只基金的最新净值；传 `code` 时返回该基金单条数据 |
| `GET /fund/today` | 当天公布的基金净值；支持 `code` 过滤 |
| `GET /fund/recent` | 最近 90 天净值；支持 `days=1..3660` 和 `code` |

`/fx` 和 `/gold` 在带 `date=YYYYMMDD` 时返回数据而不是 HTML 页面，  
并兼容天气接口的时间查询方式：`start=HHMM&end=HHMM` 查询闭合到结束分钟的区间，  
`time=HHMM` 查询该日期内最接近指定时间的记录。未传 `code` 时，`time` 返回每个品种在该日最接近该时间的记录。  
`/fund` 带 `date=YYYYMMDD` 时返回当日净值，也支持 `code`。

示例：

```text
GET /meta/ranges
GET /weather/history?days=7
GET /air/history?start_date=20260801&end_date=20260807
GET /fx/overview
GET /fx/history?code=USD,JPY,EUR&days=30
GET /fx/daily?code=USD&days=30
GET /gold/daily?code=AUTD&days=30
GET /fund/overview
GET /fund/history?code=017641&days=30
GET /fund/daily?code=017641&days=30
GET /fx?date=20260802&code=USD
GET /fx?date=20260802&start=0900&end=1130&code=JPY
GET /gold?date=20260802&time=1030&code=AUTD
GET /fund?date=20260801&code=017641
```

天气与空气质量接口继续提供 `/weather/now`、`/weather/today`、`/air/now`   
和 `/air/today`；`/weather`、`/air` 带 `date` 时支持同样的日期和时间参数。

### 本地持仓配置（可选）

可在 `web/holdings.json` 中配置本地持仓（该文件已加入 `.gitignore`，不存在时自动隐藏持仓盈亏模块）。
可复制范例文件后修改：

```sh
cp web/holdings.example.json web/holdings.json
```

```json
{
  "gold": {
    "GOLD1": { "grams": 37.42, "cost": 28460.75 },
    "GOLD2": { "grams": 640.25, "cost": 10245.5 }
  },
  "fund": {
    "394817": { "shares": 2846.37, "cost": 7359.42 },
    "示例基金": { "shares": 912.48, "cost": 1580.36 }
  }
}
```

- `gold.{code}`：`grams` 为持仓克数（`AGTD` 自动按元/千克换算），`cost` 为总成本（元）。
- `fund.{code|keyword}`：优先按基金代码精确匹配；关键字仅在唯一命中一只未匹配基金时生效，避免重复计入多只基金。

## 📝 开源协议

[DO WHAT THE FUCK YOU WANT TO PUBLIC LICENSE](https://www.wtfpl.net/txt/copying/)
