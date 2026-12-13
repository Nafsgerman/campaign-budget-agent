# Token usage and cost

Run: 500 requests, wall time 471s, LLM enabled.

| Provider | Model | Calls | Cache hits | Input tokens | Output tokens | Total tokens | Est. cost USD |
|---|---|---|---|---|---|---|---|
| Anthropic | claude-haiku-4-5 | 683 | 500 | 1,129,913 | 172,132 | 1,302,045 | 1.99 |
| Anthropic | claude-sonnet-5-5 | 326 | 0 | 2,090,591 | 606,084 | 2,696,675 | 15.36 |
| **Total** | | 1009 | | 3,220,504 | 778,216 | 3,998,720 | 17.35 |

- Average tokens per request: 7,997
- Estimated cost per request: $0.0347
- Token counts come from the API `usage` field; cache hits replay the stored usage of the original call.
- Prices used (USD per 1M input/output tokens): claude-haiku-4-5 1.0/5.0, claude-sonnet-4-5 3.0/15.0, claude-sonnet-4-6 3.0/15.0, claude-opus-4-5 5.0/25.0
- Retrieval, metric calculation, budget solving and validation are local code and use no tokens.
