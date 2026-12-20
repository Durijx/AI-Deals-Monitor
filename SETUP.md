# 部署说明

GitHub Actions 继续使用现有 Secrets `DEEPSEEK_API_KEY`、`SMTP_USER`、`SMTP_PASSWORD`、`MAIL_TO`。SMTP 默认使用 Gmail 的 SSL 端口 465。可通过原有 Variables `SMTP_HOST`、`SMTP_PORT` 和 `DEEPSEEK_MODEL` 覆盖默认值。默认分析模型为 [`deepseek-flash`](https://api-docs.deepseek.com/guides/json_mode/)。

**Monitor** 由 GitHub Actions 的托管服务器在每天北京时间 22:00 调度。定时运行只推送新的折扣、优惠或可识别的降价，检查完成后发送，实际开始时间可能有延迟。手动运行时，勾选 `dry_run` 可检查来源且跳过 DeepSeek、SMTP 和历史写入。`test_email` 可在没有候选时给现有收件人发送测试邮件，只有默认分支的正常运行会发送邮件。

```sh
python -m pip install -r requirements.txt
python -m playwright install chromium
python -m unittest discover -s tests -v
python -m unittest discover -s tests -p browser_smoke.py -v
python monitor.py --dry-run --preview-dir preview
```

`data/state.json` 保留官网基线、待发送的公开线索和已发送指纹。仓库公开时，这些记录及运行日志也可公开查看。送达指纹保留 180 天，最多 12,000 个。每次最多处理 12 个候选，剩余候选排入后续运行。抓取失败时保留对应网站基线。标记 `baseline_only` 的定价文档首次采集只建立基线，后续报告变化。DeepSeek 不可用时邮件使用本地规则整理线索。SMTP 确认后才记录已提交，若 SMTP 确认后任务中断或历史提交失败，邮件可能重复发送。

订阅源和 API 只看近 7 天的有限条目。同一活动如果换了标题且没有共享链接，可能再次出现。同一链接上对已发活动的修订依赖官网价格基线或后续独立公告。登录后优惠和地区定向优惠可能无法发现。Reddit 数据访问需要获批，Linux DO 条款限制自动监控，X 社交平台未接入。`xAI` 官网新闻仍在来源列表中。

来源说明见 [Hacker News Search API](https://hn.algolia.com/api)、[Forem API](https://developers.forem.com/api/v1)、[Reddit 数据访问政策](https://support.reddithelp.com/hc/en-us/articles/42728983564564-Responsible-Builder-Policy)和 [Linux DO 使用条款](https://linux.do/tos)。

### OpenRouter

价格来自 [Models API](https://openrouter.ai/docs/api/api-reference/models/list-all-models-and-their-properties)，公开请求使用 `output_modalities=all`。首次成功只记录价格，之后按完整模型 ID、计费项、适用阶梯及前后费率识别降价。不同项目分别报告，单项下降不代表总费用一定下降。输入、输出、缓存、图像等字段的单位因模型而异，邮件保留接口单项费率。

免费变体或标价全零的普通文本模型只有在价格完整时才报告。单看视频等媒体模型的输入输出价格无法确认免费。未公开的专用费率、暂缺或无法识别的价格不参与比较。缺失的模型和费率保留上次有效值。官网模型页单独提取明确的优惠文字。接口失败时保留对应基线，其他来源继续运行。
